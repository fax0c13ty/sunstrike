import { setTimeout as sleep } from "node:timers/promises";
import { Connection, type Reply } from "./resp.js";

export interface BrokerOptions {
  host?: string;
  port?: number;
  namespace?: string;
}

export type Duration = number | string;
export interface SetOptions { ttl?: Duration; nx?: boolean }
export interface PushOptions { delay?: Duration; deduplicationKey?: string }
export interface TakeOptions { lease?: Duration }
export interface RetryOptions { retries?: number; retryDelay?: Duration; deadLetter?: string }
export interface WorkerOptions extends TakeOptions, RetryOptions {
  once?: boolean; signal?: AbortSignal; pollMs?: number;
}
export interface Job { receipt: number; payload: string }
export type Handler<T> = (payload: T, job: Job) => void | Promise<void>;
export interface Subscription {
  close(): void;
  readonly closed: Promise<Error | undefined>;
}

function duration(option: string, value?: Duration): string[] {
  if (value === undefined) return [];
  return [option, typeof value === "number" ? `${value}ms` : value];
}

function milliseconds(value: Duration): number {
  const units: Record<string, number> = { ms: 1, s: 1000, m: 60000, h: 3600000, d: 86400000 };
  const match = /^(\d+)(ms|s|m|h|d)$/.exec(String(value));
  const ms = typeof value === "number" ? value : match ? Number(match[1]) * units[match[2]!]! : 0;
  if (!Number.isSafeInteger(ms) || ms < 1 || ms > 365 * 86400000) throw new RangeError("Invalid duration");
  return ms;
}

function integer(value: Reply | undefined): number {
  if (typeof value !== "number") throw new Error("Expected an integer reply");
  return value;
}

function text(value: Reply | undefined): string {
  if (typeof value !== "string") throw new Error("Expected a string reply");
  return value;
}

export class Broker {
  private readonly host: string;
  private readonly port: number;
  private readonly prefix: string;
  private readonly streams = new Set<Connection>();
  private commands: Connection | undefined;
  private stopped = false;

  constructor({ port = 6380, host = "127.0.0.1", namespace = "" }: BrokerOptions = {}) {
    this.host = host;
    this.port = port;
    this.prefix = namespace ? `${namespace}/` : "";
  }

  private async send(...args: string[]): Promise<Reply> {
    if (this.stopped) throw new Error("Broker closed");
    this.commands ??= new Connection(this.port, this.host, () => {
      this.commands = undefined;
    });
    return this.commands.request(...args);
  }

  async ping(message?: string): Promise<string> {
    return text(await this.send("PING", ...(message === undefined ? [] : [message])));
  }

  async dbsize(): Promise<number> {
    return integer(await this.send("DBSIZE"));
  }

  async help(): Promise<string> {
    return text(await this.send("HELP"));
  }

  async get(key: string): Promise<string | null> {
    const reply = await this.send("GET", this.prefix + key);
    return reply === null ? null : text(reply);
  }

  async set(key: string, value: string, options: SetOptions = {}): Promise<boolean> {
    const reply = await this.send("SET", this.prefix + key, value,
      ...duration("TTL", options.ttl), ...(options.nx ? ["NX"] : []));
    if (reply === null) return false;
    if (reply !== "OK") throw new Error("Unexpected SET reply");
    return true;
  }

  async delete(key: string): Promise<boolean> {
    return integer(await this.send("DEL", this.prefix + key)) === 1;
  }

  async pttl(key: string): Promise<number> {
    return integer(await this.send("PTTL", this.prefix + key));
  }

  async push(queue: string, payload: string, options: PushOptions = {}): Promise<number> {
    return integer(await this.send("QPUSH", this.prefix + queue, payload,
      ...duration("DELAY", options.delay),
      ...(options.deduplicationKey === undefined ? [] : ["DEDUP", options.deduplicationKey])));
  }

  async enqueue(queue: string, payload: unknown, options?: PushOptions): Promise<number> {
    const json = JSON.stringify(payload);
    if (json === undefined) throw new TypeError("Expected a JSON payload");
    return this.push(queue, json, options);
  }

  async take(queue: string, options: TakeOptions = {}): Promise<Job | null> {
    const reply = await this.send("QTAKE", this.prefix + queue, ...duration("LEASE", options.lease));
    if (reply === null) return null;
    if (!Array.isArray(reply) || reply.length !== 2) throw new Error("Unexpected QTAKE reply");
    return { receipt: integer(reply[0]), payload: text(reply[1]) };
  }

  async ack(queue: string, receipt: number): Promise<boolean> {
    return integer(await this.send("QACK", this.prefix + queue, String(receipt))) === 1;
  }

  async jobId(queue: string, receipt: number): Promise<number | null> {
    const reply = await this.send("QID", this.prefix + queue, String(receipt));
    return reply === null ? null : integer(reply);
  }

  async renew(queue: string, receipt: number, lease: Duration = "30s"): Promise<boolean> {
    return integer(await this.send("QRENEW", this.prefix + queue, String(receipt),
      `${milliseconds(lease)}ms`)) === 1;
  }

  async fail(queue: string, receipt: number, options: RetryOptions = {}): Promise<number> {
    const { retries = 3, retryDelay = "1s", deadLetter = queue + ":dead" } = options;
    return integer(await this.send("QFAIL", this.prefix + queue, String(receipt),
      String(retries), `${milliseconds(retryDelay)}ms`, this.prefix + deadLetter));
  }

  async depth(queue: string): Promise<number> {
    return integer(await this.send("QLEN", this.prefix + queue));
  }

  async workOnce<T = unknown>(queue: string, handler: Handler<T>, options: TakeOptions & RetryOptions = {}): Promise<boolean> {
    const interval = Math.min(2147483647, Math.max(1, milliseconds(options.lease ?? "30s") / 3));
    if (options.retries !== undefined) {
      if (!Number.isInteger(options.retries) || options.retries < 0 || options.retries > 1000)
        throw new RangeError("Expected 0 to 1000 retries");
      if (options.deadLetter === queue || options.deadLetter === "") throw new Error("Invalid dead-letter queue");
      milliseconds(options.retryDelay ?? "1s");
    }
    const job = await this.take(queue, options);
    if (!job) return false;
    const { receipt } = job;
    let pending: Promise<void> | undefined;
    let lost = false;
    const timer = setInterval(() => {
      if (pending || lost) return;
      pending = this.renew(queue, receipt, options.lease)
        .then(ok => { lost = !ok; }, () => { lost = true; })
        .finally(() => { pending = undefined; });
    }, interval);
    let failed = false;
    try {
      await handler(JSON.parse(job.payload) as T, job);
    } catch (error) {
      if (options.retries === undefined) throw error;
      failed = true;
      console.error(`Task failed on ${queue} (receipt ${receipt})`, error);
    } finally {
      clearInterval(timer);
      await pending;
    }
    if (lost) throw new Error("Job lease renewal failed");
    if (failed) {
      if (!await this.fail(queue, receipt, options)) throw new Error("Job receipt no longer valid");
      return true;
    }
    if (!await this.ack(queue, receipt)) throw new Error("Job receipt no longer valid");
    return true;
  }

  async worker<T = unknown>(queue: string, handler: Handler<T>, options: WorkerOptions = {}): Promise<boolean> {
    const { signal, pollMs = 100 } = options;
    const policy = options.once ? options : { retries: 3, ...options };
    while (!this.stopped && !signal?.aborted) {
      const processed = await this.workOnce(queue, handler, policy);
      if (options.once) return processed;
      if (!processed) {
        try {
          await sleep(pollMs, undefined, signal ? { signal } : {});
        } catch (error) {
          if (!signal?.aborted) throw error;
        }
      }
    }
    return false;
  }

  async publish(channel: string, message: string): Promise<number> {
    return integer(await this.send("PUBLISH", channel, message));
  }

  subscribe(channel: string, listener: (message: string, channel: string) => void): Promise<Subscription> {
    return this.listen("subscribe", channel, (name, payload) => listener(payload, name));
  }

  watch(prefix: string, listener: (key: string, action: string) => void): Promise<Subscription> {
    return this.listen("watch", this.prefix + prefix, listener);
  }

  private async listen(
    kind: "subscribe" | "watch",
    target: string,
    listener: (name: string, value: string) => void,
  ): Promise<Subscription> {
    if (this.stopped) throw new Error("Broker closed");
    const event = kind === "subscribe" ? "message" : "change";
    let finish!: (error?: Error) => void;
    const closed = new Promise<Error | undefined>(resolve => { finish = resolve; });
    // Install the event handler before writing: one read can contain both ACK and data.
    const stream = new Connection(this.port, this.host, error => {
      this.streams.delete(stream);
      finish(error);
    }, reply => {
      if (!Array.isArray(reply) || reply.length !== 3 || reply[0] !== event) {
        throw new Error(`Invalid ${event} event`);
      }
      const name = text(reply[1]);
      if (kind === "subscribe" ? name !== target : !name.startsWith(target)) {
        throw new Error(`Unexpected ${event} target`);
      }
      listener(name, text(reply[2]));
    });
    this.streams.add(stream);
    try {
      const ack = await stream.request(kind.toUpperCase(), target);
      if (!Array.isArray(ack) || ack.length !== 3 || ack[0] !== kind ||
          ack[1] !== target || ack[2] !== 1) {
        throw new Error(`Invalid ${kind} acknowledgment`);
      }
      return { close: () => stream.close(), closed };
    } catch (error) {
      stream.close();
      throw error;
    }
  }

  close(): void {
    this.stopped = true;
    this.commands?.close();
    for (const stream of this.streams) stream.close();
  }
}

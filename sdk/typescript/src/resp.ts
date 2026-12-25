import { createConnection, type Socket } from "node:net";

export type Reply = string | number | null | Error | Reply[];
type Frame = { value: Reply; end: number };

function encode(args: string[]): string {
  return `*${args.length}\r\n` + args.map(
    arg => `$${Buffer.byteLength(arg)}\r\n${arg}\r\n`
  ).join("");
}

// Commit the cursor only once the whole frame (including child frames) is present.
function parse(data: Buffer, start: number, depth = 0): Frame | undefined {
  if (depth > 16) throw new Error("RESP nesting limit exceeded");
  const line = data.indexOf("\r\n", start);
  if (line < 0) return;
  const tag = data.toString("ascii", start, start + 1);
  const text = data.toString("utf8", start + 1, line);
  let end = line + 2;
  if (tag === "+") return { value: text, end };
  if (tag === "-") return { value: new Error(text), end };
  const n = Number(text);
  if (!/^-?\d+$/.test(text) || !Number.isSafeInteger(n)) {
    throw new Error("Invalid RESP integer or length");
  }
  if (tag === ":") return { value: n, end };
  if ((tag !== "$" && tag !== "*") || n < -1) throw new Error("Invalid RESP frame");
  if (n === -1) return { value: null, end };
  if (tag === "$") {
    const tail = end + n;
    if (data.length < tail + 2) return;
    if (data[tail] !== 13 || data[tail + 1] !== 10) throw new Error("Invalid bulk terminator");
    return { value: data.toString("utf8", end, tail), end: tail + 2 };
  }
  const value: Reply[] = [];
  for (let i = 0; i < n; i++) {
    const child = parse(data, end, depth + 1);
    if (!child) return;
    value.push(child.value);
    end = child.end;
  }
  return { value, end };
}

type Pending = { resolve: (reply: Reply) => void; reject: (error: Error) => void };

export class Connection {
  private readonly socket: Socket;
  private readonly pending: Pending[] = [];
  private buffer: Buffer = Buffer.alloc(0);
  private stopped = false;

  constructor(
    port: number,
    host: string,
    private readonly onClose: (error?: Error) => void,
    private readonly onEvent?: (reply: Reply) => void,
  ) {
    this.socket = createConnection({ port, host });
    this.socket.on("error", error => this.close(error));
    this.socket.on("close", () => this.close(new Error("Broker disconnected")));
    this.socket.on("data", (chunk: Buffer) => {
      try {
        this.buffer = this.buffer.length ? Buffer.concat([this.buffer, chunk]) : chunk;
        while (!this.stopped && this.buffer.length) {
          const frame = parse(this.buffer, 0);
          if (!frame) break;
          this.buffer = this.buffer.subarray(frame.end);
          const next = this.pending.shift();
          if (next) {
            if (frame.value instanceof Error) next.reject(frame.value);
            else next.resolve(frame.value);
          } else if (frame.value instanceof Error) throw frame.value;
          else if (this.onEvent) this.onEvent(frame.value);
          else throw new Error("Unexpected broker reply");
        }
      } catch (error) {
        this.close(error instanceof Error ? error : new Error(String(error)));
      }
    });
  }

  async request(...args: string[]): Promise<Reply> {
    if (this.stopped) throw new Error("Connection closed");
    const frame = encode(args);
    return new Promise<Reply>((resolve, reject) => {
      this.pending.push({ resolve, reject });
      this.socket.write(frame);
    });
  }

  close(error?: Error): void {
    if (this.stopped) return;
    this.stopped = true;
    this.socket.destroy();
    for (const request of this.pending.splice(0)) {
      request.reject(error ?? new Error("Connection closed"));
    }
    this.onClose(error);
  }
}

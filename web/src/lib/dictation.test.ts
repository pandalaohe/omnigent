// Tests for the dictation socket protocol parsing. The DictationSession
// transport itself (mic + AudioWorklet + WebSocket) can't run in jsdom;
// its behavior against the component is pinned in ComposerMicButton.test.tsx
// with a mocked session, and the full loop runs in the Playwright e2e test
// against the server's fake engine.

import { afterEach, describe, expect, it, vi } from "vitest";
import { DictationSession, parseDictationEvent, restoreDictationPunctuation } from "./dictation";

afterEach(() => vi.unstubAllGlobals());

describe("parseDictationEvent", () => {
  it("parses the transcript event shapes", () => {
    expect(parseDictationEvent('{"type":"ready"}')).toEqual({ type: "ready" });
    expect(parseDictationEvent('{"type":"partial","text":"hel"}')).toEqual({
      type: "partial",
      text: "hel",
    });
    expect(parseDictationEvent('{"type":"final","text":"hello."}')).toEqual({
      type: "final",
      text: "hello.",
    });
    expect(parseDictationEvent('{"type":"stopped","text":""}')).toEqual({
      type: "stopped",
      text: "",
    });
    expect(parseDictationEvent('{"type":"error","message":"boom"}')).toEqual({
      type: "error",
      message: "boom",
    });
  });

  it("returns null for malformed or unknown frames", () => {
    expect(parseDictationEvent("not json")).toBeNull();
    expect(parseDictationEvent("42")).toBeNull();
    expect(parseDictationEvent("null")).toBeNull();
    expect(parseDictationEvent('{"type":"future-thing"}')).toBeNull();
    // Known types with a missing/mistyped payload are dropped, not crashed on.
    expect(parseDictationEvent('{"type":"partial"}')).toBeNull();
    expect(parseDictationEvent('{"type":"partial","text":7}')).toBeNull();
    expect(parseDictationEvent('{"type":"error"}')).toBeNull();
  });
});

describe("restoreDictationPunctuation", () => {
  it("posts a completed transcript and returns display-ready text", async () => {
    const fetchMock = vi.fn(
      async () =>
        new Response(JSON.stringify({ text: "你好，世界！" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(restoreDictationPunctuation("你好世界")).resolves.toBe("你好，世界！");
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/dictation/punctuation",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ text: "你好世界" }),
      }),
    );
  });

  it("rejects malformed responses so the composer can preserve raw text", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 })),
    );
    await expect(restoreDictationPunctuation("你好世界")).rejects.toThrow("did not contain text");
  });
});

it("preserves cleaned tail and typed loss metadata", () => {
  expect(
    parseDictationEvent(
      '{"type":"stopped","text":"A.","raw":"a","cleaned":true,"undelivered":{"segments":1,"seconds":0.4}}',
    ),
  ).toEqual({
    type: "stopped",
    text: "A.",
    raw: "a",
    cleaned: true,
    undelivered: { segments: 1, seconds: 0.4 },
  });
  expect(
    parseDictationEvent(
      '{"type":"error","message":"failed","code":"third_party_failed","undelivered":{"segments":2,"seconds":1}}',
    ),
  ).toEqual({
    type: "error",
    message: "failed",
    code: "third_party_failed",
    undelivered: { segments: 2, seconds: 1 },
  });
});

it("parses hosted processing and failed audio ranges", () => {
  expect(parseDictationEvent('{"type":"processing"}')).toEqual({ type: "processing" });
  expect(parseDictationEvent('{"type":"ready","whole_take":true}')).toEqual({
    type: "ready",
    whole_take: true,
  });
  expect(parseDictationEvent('{"type":"stopped","text":"kept","retry_ranges":[[0,640]]}')).toEqual({
    type: "stopped",
    text: "kept",
    retry_ranges: [[0, 640]],
  });
});

it("waits beyond the relay timer for a whole-take result", async () => {
  vi.useFakeTimers();
  const socket = {
    readyState: 1,
    send: vi.fn(),
    close: vi.fn(),
    onmessage: null as ((msg: { data: string }) => void) | null,
  };
  const port = {
    onmessage: null as ((msg: { data: null }) => void) | null,
    postMessage: () => port.onmessage?.({ data: null }),
  };
  const take: DictationSession = Reflect.construct(DictationSession, [
    { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn() },
    socket,
    { getTracks: () => [{ stop: vi.fn() }] },
    { state: "closed" },
    { port },
  ]);
  try {
    const stopped = take.stop();
    await Promise.resolve();
    socket.onmessage?.({ data: '{"type":"processing"}' });
    await vi.advanceTimersByTimeAsync(16000);
    expect(socket.close).not.toHaveBeenCalled();
    socket.onmessage?.({ data: '{"type":"stopped","text":"whole take"}' });
    await expect(stopped).resolves.toEqual({ type: "stopped", text: "whole take" });
  } finally {
    take.cancel();
    vi.useRealTimers();
  }
});

it.each([false, true])(
  "retries only uncommitted PCM (disconnect before stopped: %s)",
  async (disconnected) => {
    const sent: unknown[] = [];
    const delivered = vi.fn();
    const originalSocket = {
      readyState: 1,
      send: vi.fn(),
      close: vi.fn(),
      onmessage: null as ((msg: { data: string }) => void) | null,
      onclose: null as (() => void) | null,
    };
    const port = {
      onmessage: null as ((msg: { data: Int16Array | null }) => void) | null,
      postMessage: () => port.onmessage?.({ data: null }),
    };
    const take: DictationSession = Reflect.construct(DictationSession, [
      { onPartial: vi.fn(), onFinal: delivered, onError: vi.fn() },
      originalSocket,
      { getTracks: () => [{ stop: vi.fn() }] },
      { state: "closed" },
      { port },
      true,
    ]);
    const input = new Int16Array([1, 2, 3, 4]);
    port.onmessage?.({ data: input });
    const stopped = take.stop();
    await Promise.resolve();
    if (disconnected) {
      originalSocket.onmessage?.({ data: '{"type":"final","text":"uncommitted prefix"}' });
      expect(delivered).not.toHaveBeenCalled();
      originalSocket.onclose?.();
    } else {
      originalSocket.onmessage?.({
        data: JSON.stringify({
          type: "stopped",
          text: "kept",
          undelivered: { segments: 1, seconds: 0.000125 },
          retry_ranges: [[2, 6]],
        }),
      });
    }
    const first = await stopped;
    if (disconnected) expect(first.text).toBe("");
    let replayMessage: (data: string) => void = () => {};
    const replayUrls: string[] = [];
    vi.stubGlobal(
      "WebSocket",
      class {
        static OPEN = 1;
        readyState = 1;
        onmessage = null as ((msg: { data: string }) => void) | null;
        constructor(url: string) {
          replayUrls.push(url);
          replayMessage = (data) => this.onmessage?.({ data });
        }
        send(data: unknown) {
          sent.push(data);
        }
        close() {}
      },
    );
    const retried = take.retry();
    expect(replayUrls[0]).toContain("mode=whole_take");
    replayMessage('{"type":"ready","whole_take":true}');
    await Promise.resolve();
    await Promise.resolve();
    expect(Array.from(sent[0] as Int16Array)).toEqual(disconnected ? [1, 2, 3, 4] : [2, 3]);
    expect((sent[0] as Int16Array).buffer).toBe(input.buffer);
    replayMessage('{"type":"final","text":"prefix"}');
    expect(delivered).not.toHaveBeenCalled();
    replayMessage('{"type":"stopped","text":"recovered"}');
    await expect(retried).resolves.toMatchObject({ text: "prefix recovered" });
    await expect(take.retry()).resolves.toEqual({ text: "" });
    take.cancel();
  },
);

it("marks streaming stop as failed on abrupt disconnect or timeout, not clean empty stopped", async () => {
  vi.useFakeTimers();
  const makeTake = () => {
    const socket = {
      readyState: 1,
      send: vi.fn(),
      close: vi.fn(),
      onmessage: null as ((msg: { data: string }) => void) | null,
      onclose: null as (() => void) | null,
    };
    const port = {
      onmessage: null as ((msg: { data: null }) => void) | null,
      postMessage: () => port.onmessage?.({ data: null }),
    };
    const take: DictationSession = Reflect.construct(DictationSession, [
      { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn() },
      socket,
      { getTracks: () => [{ stop: vi.fn() }] },
      { state: "closed" },
      { port },
    ]);
    return { take, socket };
  };

  try {
    // 1. Abrupt socket close during stop → failed: true
    const closed = makeTake();
    const closedStop = closed.take.stop();
    await Promise.resolve();
    closed.socket.onclose?.();
    await expect(closedStop).resolves.toMatchObject({ text: "", failed: true });

    // 2. Stop timeout → failed: true
    const timedOut = makeTake();
    const timedOutStop = timedOut.take.stop();
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(16_000);
    await expect(timedOutStop).resolves.toMatchObject({ text: "", failed: true });

    // 3. Clean empty stopped frame → failed undefined
    const clean = makeTake();
    const cleanStop = clean.take.stop();
    await Promise.resolve();
    clean.socket.onmessage?.({ data: '{"type":"stopped","text":""}' });
    const cleanTail = await cleanStop;
    expect(cleanTail.text).toBe("");
    expect(cleanTail.failed).toBeUndefined();
  } finally {
    vi.useRealTimers();
  }
});

it("exposes isWholeTake and delivers live partials and finals immediately when streaming", async () => {
  const onPartial = vi.fn();
  const onFinal = vi.fn();
  const socket = {
    readyState: 1,
    send: vi.fn(),
    close: vi.fn(),
    onmessage: null as ((msg: { data: string }) => void) | null,
    onclose: null as (() => void) | null,
  };
  const port = {
    onmessage: null as ((msg: { data: null }) => void) | null,
    postMessage: () => port.onmessage?.({ data: null }),
  };
  const streamingTake: DictationSession = Reflect.construct(DictationSession, [
    { onPartial, onFinal, onError: vi.fn() },
    socket,
    { getTracks: () => [{ stop: vi.fn() }] },
    { state: "closed" },
    { port },
    false,
  ]);
  expect(streamingTake.isWholeTake).toBe(false);
  expect(streamingTake.hasRetainedAudio).toBe(false);
  socket.onmessage?.({ data: '{"type":"partial","text":"你好 wor"}' });
  expect(onPartial).toHaveBeenCalledWith("你好 wor");
  socket.onmessage?.({ data: '{"type":"final","text":"你好 world。"}' });
  expect(onFinal).toHaveBeenCalledWith("你好 world。", { type: "final", text: "你好 world。" });
  const stopped = streamingTake.stop();
  await Promise.resolve();
  socket.onmessage?.({ data: '{"type":"stopped","text":"收尾。"}' });
  await expect(stopped).resolves.toMatchObject({ text: "收尾。" });

  const wholeTake: DictationSession = Reflect.construct(DictationSession, [
    { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn() },
    socket,
    { getTracks: () => [{ stop: vi.fn() }] },
    { state: "closed" },
    { port },
    true,
  ]);
  expect(wholeTake.isWholeTake).toBe(true);
  expect(wholeTake.hasRetainedAudio).toBe(false);
  wholeTake.cancel();
});

it("rejects and cleans up startup when a suspended AudioContext fails to resume", async () => {
  vi.useFakeTimers();
  const stopTrack = vi.fn();
  const closeSocket = vi.fn();
  const closeAudio = vi.fn(async () => {});
  vi.stubGlobal("navigator", {
    mediaDevices: {
      getUserMedia: vi.fn(async () => ({ getTracks: () => [{ stop: stopTrack }] })),
    },
  });
  vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:worklet") });
  vi.stubGlobal(
    "WebSocket",
    class {
      static OPEN = 1;
      readyState = 1;
      binaryType = "arraybuffer";
      onmessage: ((msg: { data: string }) => void) | null = null;
      onclose: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor() {
        queueMicrotask(() => this.onmessage?.({ data: '{"type":"ready"}' }));
      }
      addEventListener() {}
      removeEventListener() {}
      send() {}
      close() {
        this.readyState = 3;
        closeSocket();
      }
    },
  );
  vi.stubGlobal(
    "AudioContext",
    class {
      state = "suspended";
      destination = {};
      audioWorklet = { addModule: vi.fn(async () => {}) };
      resume = vi.fn(() => new Promise<void>(() => {}));
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn() }));
      createGain = vi.fn(() => ({ gain: { value: 0 }, connect: vi.fn() }));
      close = vi.fn(async () => {
        this.state = "closed";
        await closeAudio();
      });
    },
  );
  vi.stubGlobal(
    "AudioWorkletNode",
    class {
      port = { onmessage: null, postMessage: vi.fn() };
      connect = vi.fn();
    },
  );

  try {
    const startPromise = DictationSession.start({
      onPartial: vi.fn(),
      onFinal: vi.fn(),
      onError: vi.fn(),
    });
    const rejection = expect(startPromise).rejects.toThrow("suspended");
    await vi.advanceTimersByTimeAsync(300);
    await rejection;
    expect(stopTrack).toHaveBeenCalledTimes(1);
    expect(closeSocket).toHaveBeenCalledTimes(1);
    expect(closeAudio).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});

it("preserves retained audio when retry negotiates a non-whole-take socket", async () => {
  const sent: unknown[] = [];
  const closed = vi.fn();
  vi.stubGlobal(
    "WebSocket",
    class {
      static OPEN = 1;
      readyState = 1;
      onmessage: ((msg: { data: string }) => void) | null = null;
      onclose: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(_url: string) {
        // Server omits whole_take: true (mode mismatch).
        queueMicrotask(() => this.onmessage?.({ data: '{"type":"ready"}' }));
      }
      send(data: unknown) {
        sent.push(data);
      }
      close() {
        this.readyState = 3;
        closed();
      }
    },
  );
  const workletPort = {
    onmessage: null as ((msg: { data: Int16Array | null }) => void) | null,
    postMessage: vi.fn(),
  };
  const session: DictationSession = Reflect.construct(DictationSession, [
    { onPartial: vi.fn(), onFinal: vi.fn(), onError: vi.fn() },
    { readyState: 3, send: vi.fn(), close: vi.fn(), onmessage: null, onclose: null },
    { getTracks: () => [] },
    { state: "closed" },
    { port: workletPort },
    true,
  ]);
  // Feed one PCM chunk so the session retains audio for retry.
  workletPort.onmessage?.({ data: new Int16Array([100, -100, 200]) });
  expect(session.hasRetainedAudio).toBe(true);

  await expect(session.retry()).rejects.toThrow("whole-take");
  expect(sent).toEqual([]);
  expect(closed).toHaveBeenCalledTimes(1);
  expect(session.hasRetainedAudio).toBe(true);
});

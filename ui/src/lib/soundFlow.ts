// A player that is given its sound while it is still being made (`readAloud.ts`). An address that a sound arrives at piece by
// piece stalls in WebKit; a source the page itself fills plays from the first piece on, everywhere it exists.

/** The kind of source this browser can fill with MP3. An iPhone knows only the managed one, a Mac both. */
function sourceKind(): typeof MediaSource | null {
  const Kind = (window as { ManagedMediaSource?: typeof MediaSource }).ManagedMediaSource ?? window.MediaSource;
  return Kind?.isTypeSupported('audio/mpeg') ? Kind : null;
}

export type SoundFlow = {
  /** Fulfilled when it sounds, refused when the phone does not let it. */
  began: Promise<void>;
  /** Gives the player more, and waits until it has taken it. */
  add: (mp3: Uint8Array<ArrayBuffer>) => Promise<void>;
  /** How many seconds it holds that have not sounded yet. */
  left: () => number;
  /** Nothing more comes: it ends where its sound ends. */
  end: () => void;
  /** Given up: what still waits for the player to open or to take something is refused, and nothing of it is kept. */
  close: () => void;
};

/** Opens `player` for a sound that comes later. In the tap itself, or a phone does not let it out. Null where this browser cannot. */
export function openSoundFlow(player: HTMLAudioElement): SoundFlow | null {
  const Kind = sourceKind();
  if (!Kind) return null;
  const source = new Kind();
  const address = URL.createObjectURL(source);
  const opened = new Promise<SourceBuffer>((resolve, reject) => {
    source.addEventListener('sourceopen', () => {
      URL.revokeObjectURL(address);
      try {
        resolve(source.addSourceBuffer('audio/mpeg'));
      } catch (error) {
        reject(error as Error);
      }
    }, { once: true });
  });
  opened.catch(() => undefined);
  let close!: () => void;
  const closed = new Promise<never>((_, reject) => {
    close = () => {
      URL.revokeObjectURL(address);
      reject(new Error('closed'));
    };
  });
  closed.catch(() => undefined);
  // WebKit opens a managed source only for a player that plays on this device alone.
  player.disableRemotePlayback = true;
  player.loop = false;
  player.src = address;
  const began = player.play();
  began.catch(() => undefined);
  return {
    began,
    add: async (mp3) => {
      const buffer = await Promise.race([opened, closed]);
      await Promise.race([closed, new Promise<void>((resolve, reject) => {
        buffer.onupdateend = () => resolve();
        buffer.onerror = () => reject(new Error('unplayable'));
        buffer.appendBuffer(mp3);
      })]);
    },
    left: () => {
      const { buffered, currentTime } = player;
      return buffered.length ? buffered.end(buffered.length - 1) - currentTime : 0;
    },
    end: () => {
      if (source.readyState === 'open') source.endOfStream();
    },
    close,
  };
}

/** The sounds of a piece that the host sends while it is being made (`core/speech_stream.py`), as they come. Only `done` ends
 *  it well: an `abort`, or a connection that just ends, is a broken piece. */
export async function* soundsOf(answer: Response): AsyncGenerator<Uint8Array<ArrayBuffer>> {
  const reader = answer.body!.getReader();
  const decoder = new TextDecoder();
  let rest = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) throw new Error('broken');
      const events = (rest + decoder.decode(value, { stream: true })).split('\n\n');
      rest = events.pop()!;
      for (const each of events) {
        const [, name, data] = /^event: (\w+)\ndata: (.*)$/.exec(each) ?? [];
        if (name === 'done') return;
        if (name !== 'audio') throw new Error('broken');
        yield Uint8Array.from(atob((JSON.parse(data!) as { mp3_b64: string }).mp3_b64), (byte) => byte.charCodeAt(0));
      }
    }
  } finally {
    void reader.cancel().catch(() => undefined);
  }
}

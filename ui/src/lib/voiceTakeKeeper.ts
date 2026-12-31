import type { VoiceTranscriptionSegment } from './voiceTranscription';
import {
  deleteVoiceTake,
  readVoiceTakes,
  saveVoiceTake,
  saveVoiceTakeAudio,
  updateVoiceTake,
  setVoiceTakeLive,
  voiceTakeFence,
  type VoiceTake,
  type VoiceTakeFence,
  type VoiceTakeIntent,
  type VoiceTakeSegmentInfo,
} from './voiceTakeStore';

/** Where a kept take's words go, and how (lib/voiceTakeStore). */
export type VoiceTakeKeep = {
  target: string;
  intent: VoiceTakeIntent;
};

/**
 * Keeps one take on the device while a surface records and transcribes it: its details and
 * audio as they are produced, its text once it is transcribed, until its words land or the
 * reader discards it. Writes go out in order; nothing written after the take ended can bring
 * it back. Every write is best effort (lib/voiceTakeStore).
 */
export class VoiceTakeKeeper {
  private readonly take: VoiceTake;
  /** The reader and sign-out generation the take began under: no write lands after either
   *  changed, so a sign-out (in any tab) cannot be undone by a take still running here. */
  private fence: VoiceTakeFence | null = null;
  private writes: Promise<unknown> = Promise.resolve();
  private ended = false;
  private forgotten = false;
  /** The take's record was written once: every later write only updates it, so a take another
   *  tab discarded or sent meanwhile stays gone. */
  private created = false;

  constructor(id: string, keep: VoiceTakeKeep) {
    const now = Date.now();
    this.take = {
      id,
      target: keep.target,
      intent: keep.intent,
      createdAt: now,
      updatedAt: now,
      status: 'recording',
      segments: [],
    };
  }

  /** The take started recording: it is stored, and held by its surface. */
  begin(): void {
    this.fence = voiceTakeFence();
    setVoiceTakeLive(this.take.id, true);
    this.save();
  }

  /** One recorded segment (null audio: the finalize-only marker of a take that ended on a
   *  segment boundary). */
  segment(segment: Pick<VoiceTranscriptionSegment, 'sequence' | 'final' | 'durationMs' | 'overlapMs'>, audio: Blob | null): void {
    if (this.ended) return;
    const info: VoiceTakeSegmentInfo = {
      sequence: segment.sequence,
      final: segment.final,
      durationMs: segment.durationMs ?? 0,
      ...(segment.overlapMs ? { overlapMs: segment.overlapMs } : {}),
      ...(audio ? {} : { empty: true }),
    };
    this.take.segments = [...this.take.segments.filter((kept) => kept.sequence !== info.sequence), info];
    this.save();
    this.queue(() => saveVoiceTakeAudio(this.take.id, info.sequence, audio, this.currentFence()));
  }

  /** Recording ended without text yet. */
  pending(): void {
    if (this.ended) return;
    this.take.status = 'pending';
    delete this.take.text;
    this.save();
  }

  /** Transfer a kept take from a pending home target to the newly adopted session id.
   *  Also migrates an already-`setAside()` take in place without resurrecting a deleted one or
   *  overwriting newer pending-voice transcription state. */
  retarget(target: string): void {
    if (this.forgotten || !target || this.take.target === target) return;
    const previousTarget = this.take.target;
    this.take.target = target;
    if (!this.created) return;
    if (!this.ended) {
      this.save();
      return;
    }
    this.queue(async () => {
      const stored = (await readVoiceTakes(previousTarget)).find((item) => item.id === this.take.id);
      if (!stored) return;
      await updateVoiceTake({ ...stored, target, updatedAt: Date.now() }, this.currentFence());
    });
  }

  /** Transcribed: the text is kept until it lands. */
  transcribed(text: string): void {
    if (this.ended) return;
    this.take.status = 'transcribed';
    this.take.text = text;
    this.save();
  }

  /** Records or clears the `client_message_id` of an in-flight / uncertain send so a detached
   *  or reloaded card reuses the exact same id, and a certain refusal clears it. */
  setClientMessageId(clientMessageId: string | undefined): void {
    if (this.ended) return;
    if (this.take.clientMessageId === clientMessageId) return;
    if (clientMessageId) this.take.clientMessageId = clientMessageId;
    else delete this.take.clientMessageId;
    this.save();
  }

  /** Its words were inserted or sent, or the reader discarded it: deleted, after any write
   *  still queued. */
  forget(): void {
    if (this.ended) return;
    this.ended = true;
    this.forgotten = true;
    // Held until it is gone: the pending voice items never see it in between.
    this.queue(async () => {
      await deleteVoiceTake(this.take.id);
      setVoiceTakeLive(this.take.id, false);
    });
  }

  /** Its surface is gone: the take stays on the device, for the pending voice items, once
   *  every write about it has landed. */
  release(): void {
    this.queue(async () => setVoiceTakeLive(this.take.id, false));
  }

  /** The reader stopped waiting for its words: it stays on the device as a pending voice item,
   *  marked so that no page tries it on its own as it first shows it (`VoiceTake.setAside`).
   *  Nothing this keeper does after this changes it. */
  setAside(): void {
    if (this.ended) return;
    if (this.take.status === 'recording') {
      this.take.status = 'pending';
      delete this.take.text;
    }
    this.take.setAside = true;
    this.save();
    this.release();
    this.ended = true;
  }

  private save(): void {
    if (this.ended) return;
    this.take.updatedAt = Date.now();
    const snapshot: VoiceTake = { ...this.take, segments: [...this.take.segments] };
    const create = !this.created;
    this.created = true;
    this.queue(() => (create
      ? saveVoiceTake(snapshot, this.currentFence())
      : updateVoiceTake(snapshot, this.currentFence())));
  }

  /** The fence from `begin`, or the reader's now for a keeper that never began. */
  private currentFence(): VoiceTakeFence | null {
    return this.fence ?? voiceTakeFence();
  }

  private queue(write: () => Promise<unknown>): void {
    this.writes = this.writes.then(write, write).catch(() => undefined);
  }
}

# CoreS3: end a farewell quietly

## Contract

Treat a capture as a farewell only if the entire transcription matches after lowercasing and dropping whitespace, Unicode punctuation, and the two tilde forms `~` and `～`. Keep other symbols. The fixed Chinese phrases mean “let's stop chatting,” “bye” (including the homophone), “goodbye,” “nothing else,” “no need,” “that's it,” or “stand down.” The English forms are `bye`, `byebye`, `goodbye`, and `nevermind`. A request to tell someone else goodbye is an ordinary input. Empty recognition and local controls keep their existing behavior.

Where transcription precedes the answer, the listener takes the existing farewell exit before local controls or a partner request. Managed and idle connections return the device to standby by closing the link. The farewell creates no Session message, Delivery, speech, or unread result. Reconnect starts normally. A legacy fallback records the farewell in its existing private device transcript. Legacy realtime learns the final input transcription after it may have already emitted audio or started a consultation. Use the same matcher at that final boundary to end the conversation; existing speech and timing stay intact.

The host owns the matcher without importing the optional listener. A listener running with a current host uses that matcher; a listener running with an older host without the module uses the same local predicate. No new dependency or protocol field.

Other phrasings, such as telling the partner to get back to work, still enter the bound Session. The existing guidance asks the model to use `<silent>reason</silent>` when a farewell or acknowledgment needs no reply. The guidance remains in the same model body before the original words. Managed work still receives its existing immediate handoff. A purely silent model completion finishes the Turn normally and adds no spoken result, result badge, or playback receipt; reconnect does not create or replay a result. The original question remains in the Session. Existing #6998 playback and result eligibility are unchanged.

## Verification

Use signed loopback WSS through the managed listener and Unix socket with isolated state, local codec, and scripted transcription, speech, and model responses. Assert the exact-phrase exit has no speech, Session rows or pending result. Hold the actual partner model stream open until the handoff drains, then complete with a silent block. Read the durable Turn and absence of a visible result, check the idle return and reconnect, and keep a whole-utterance negative control. Reuse the legacy realtime replay to test both fallback transcription and final transcription, including the audio emitted before the legacy final transcript. These are protocol and persistence checks, not a live provider or acoustic test.

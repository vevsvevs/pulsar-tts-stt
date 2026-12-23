"""Change only program metadata after Wyoming has assembled both engines."""


def identify(event):
    if event.type == "info":
        for key, label in (("tts", "Pulsar TTS Realtime"), ("asr", "Pulsar STT Realtime")):
            for program in event.data.get(key) or []:
                program.update(name=label, description=label)
    return event

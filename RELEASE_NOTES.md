<!-- release: v2.12.2025 -->

## Restore Normal no longer shows a false error

Running **PowerSync: Restore Normal** from Developer tools could show "expected a dictionary, but got NoneType" on non-Tesla batteries, even when it worked. Home Assistant now shows whether the restore succeeded.

Update through HACS and restart Home Assistant.

# GitHub sync

`agent.py` runs on the remote computer, `gui.py` + `receiver.py` on the user's own computer, `relay.py` on both.
Standard library only, plus the `rclone` program. README.md has the full steps.

## If you are on the remote computer

1. Run `powershell -ExecutionPolicy Bypass -File .\setup_remote.ps1`. It changes nothing.
   Ask the user before you add `-Install`.
2. The user types `python agent.py pair` in a visible terminal and pastes the code there.
   Never ask for the code in the chat, and don't read or print `agent_data\rclone.conf`: it holds a login.
3. Run `python agent.py start --roots D`, then `python agent.py status`. Share only what the user names.
4. Problems: read `agent_data\agent.log`. Stop with `python agent.py stop`.

## If you change the code

- Never replace a file on Drive while the other side may read it; write a new name (see `Job.report`).
- Deleting on Drive is permanent, so it may only touch `req`, `res` and `data` inside the relay folder.
- Tests: `python tests/test_sync.py Formats` (also `WholeFolder`, `StopAndResume`, `AgentDies`; they can run at once).

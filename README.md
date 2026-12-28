# GitHub sync

Browse the drives of a remote Windows computer and copy files or folders to your own computer.
The files travel through your own Google Drive with [rclone](https://rclone.org). No VPN, no tunnel,
no open ports. The remote computer shows no window; your computer has the window with a progress bar
and speeds. GitHub only delivers this code, never your files.

```
remote computer                  Google Drive                 your computer
agent.py (no window)  -- up -->  GitHubSync folder  -- down -->  gui.py
```

The agent only reads. It shares nothing except the drives or folders you name when you start it.

## Your computer (once)

1. Python 3.9+ and rclone are installed, and rclone has a Google Drive remote called `gdrive` with
   [its own client id](https://rclone.org/drive/#making-your-own-client-id).
2. Double-click `GitHub sync.cmd`.
3. Click **Pair remote computer…** and sign in to Google. The pairing code is now on your clipboard.

## Remote computer (once)

```powershell
git clone https://github.com/Apn0/github-sync.git
```

```powershell
cd github-sync
```

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_remote.ps1
```

If something is missing, run it again with `-Install`. Then paste the pairing code here (it stays invisible):

```powershell
python agent.py pair
```

## Every time

Remote computer, sharing drive D:

```powershell
python agent.py start --roots D
```

It keeps running in the background until `python agent.py stop` or a restart of that computer.
`python agent.py status` shows whether it runs. To share more: `--roots D C`.

Your computer: open `GitHub sync.cmd`, select files or folders (Ctrl for several), choose where to save,
click **Transfer**. The light part of the bar is on Google Drive, the dark part is saved on your computer.

## Good to know

- **Stop and resume:** transfers continue where they stopped, also after closing the window or a restart.
- **Nothing is overwritten:** if `Photos` already exists, the new one becomes `Photos (2)`.
- **Files that can't be read** (locked, no permission, changed during the transfer) are skipped and listed
  in `<name> - not copied.txt`. Every other byte is checked with a checksum.
- **Google Drive space:** at most about 0.5 GB at a time. Parts are deleted permanently as soon as they
  have arrived. Only the `GitHubSync` folder is ever touched.
- **Google's limit** is about 750 GB of uploads per day.
- **The pairing code is a password.** It gives access to the Drive files made with your rclone client id,
  not to the rest of your Drive. Never put it in a chat, an issue or a commit. It is stored on the remote
  computer in `agent_data\rclone.conf`.
- **Undo pairing:** stop the agent and delete `agent_data`. Removing the app's access in your Google account
  works too, but also signs out rclone on your own computer.

## Tests

```powershell
python -m unittest discover tests -v
```

They use a local folder in place of Google Drive.

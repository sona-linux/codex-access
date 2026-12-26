# Codex accessibility for Sona

Created by [Paradox](https://www.paradoxaccessible.com) to let blind and low-vision developers use Codex on Sona with a keyboard and screen reader.

The package sits in front of the normal interactive `codex` command and keeps the Codex terminal UI. It reads structured events from a private local Codex App Server connection. The included Codex skill explains how to use and troubleshoot the integration.

## Keyboard overlay

Run `codex` from a desktop terminal to open the accessible window automatically. The overlay uses the running Codex App Server and presents GTK controls to Linda and Orca.

| Keys | Action |
| --- | --- |
| Tab and Shift+Tab | Cycle through Send, Prompt, Add files, Confirmation when pending, Choose ChatGPT model, Access layers, and Menu. |
| Alt+V | Switch between the main view and the read-only conversation. Use the arrow keys to read by line and press Alt+V again to return to the same main control. |
| Ctrl+Enter | Send the prompt from the multiline editor. |
| Escape | Return to your place in the transcript. |
| H and Shift+H | Move to the next or previous transcript heading. From a message heading, press Down or Enter to focus and hear its text. Ctrl+R reads the current message again. |
| Ctrl+N | Open the File menu. Ctrl+Shift+O starts a new chat directly. |
| Alt+M, Ctrl+K, or Ctrl+Shift+P | Open the menu. Use Tab, Shift+Tab, Up, or Down to move through buttons, Enter to select, and Escape to close. |
| Ctrl+Shift+M | Open the model picker. |
| Alt+C or Ctrl+W | Close the overlay chat. Saved chats remain available. |
| Ctrl+Alt+C | List saved chats. |
| Ctrl+/ | Open keyboard help. |

When a confirmation is pending, Tab from Add files to Confirmation and press Space. Use Up or Down to choose an answer and Enter or Space to submit it. You can also open it from its transcript heading. Ctrl+R reads the request. Escape closes the prompt so you can review the transcript and return to it. Codex may also ask for structured input through the terminal.

The overlay announces thinking, progress, and completed replies while focus is outside the transcript. Move to the transcript to pause automatic progress and reply announcements. Pending confirmations are still announced.

The overlay follows the terminal chat at startup. Opening another chat in the overlay selects that chat in the overlay, while the native terminal keeps its own selection. Close the overlay window to return to the terminal. Shift+5 reopens it. Use `SONA_CODEX_OVERLAY=0 codex` to launch without opening the overlay automatically.

## Test on the Sona desktop

Open a new terminal and run `codex`. In an already open Bash shell, run `source ~/.bashrc` first. Start by pressing Shift+3 and listen for “Speak all.”

| Shortcut | What to test |
| --- | --- |
| Shift+1 | Hear the current status, latest reply, or pending decision and its keys. Press twice quickly to hear the current step or its latest output. |
| Ctrl+Shift+1 | Open the model picker for the current conversation. Press twice quickly to open the message box instead. Tab from the message box to Send. |
| Ctrl+Shift+2 | Hear the text Codex has given for the current turn and its current step. |
| Shift+2 | Hear the last submitted prompt. |
| Shift+3 | Cycle through Speak all, Important prompts only, and Completed replies only. The session starts in Completed replies only. |
| Shift+4 | Turn the Sona accessibility features off or back on. |
| Shift+5 | Reopen the overlay if it launched at startup. With automatic startup disabled, open the classic transcript dialog. |
| Shift+6 | Choose files, review the selected paths, and send a message. Supported images attach to the request. Other files are referenced by local path and remain subject to Codex’s existing file access. |

The default Sona terminal sends Shift+1 through Shift+6 as punctuation. In Codex, press Control+] before the next character to type one of those symbols literally. Bracketed paste remains literal. If your terminal cannot send Ctrl+Shift+1 or Ctrl+Shift+2 separately, press Ctrl+] then the unshifted digit 1 or 2. For the message box, repeat Ctrl+] then 1 quickly. Terminals that report modified keys can use `SONA_CODEX_LEGACY_KEYS=0 codex` to keep the punctuation characters available without quoting. `SONA_CODEX_ACCESS=0 codex` opens standard Codex.

## Sona update package

Sona enables the integration by default through the `sona.codexAccess.enable` NixOS option. The option `sona.codexAccess.codex` says which Codex it stands in front of. Sona sets it to its own, which is newer than NixOS's.

The app server started by the integration uses its own speech routing so Sona’s existing completion notification does not repeat the same reply. Linda receives announcements through Sona’s existing speech socket. If that connection is unavailable, Speech Dispatcher handles announcements, and GTK exposes the two dialogs to the desktop screen reader.

The app server starts first, and the terminal opens when it answers. At the very first start Codex writes its databases, which can take longer than its terminal waits when an update keeps the disk busy. After five seconds the terminal says “Codex is still starting.”

Run `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v test_access` for keyboard, event, and start fixtures. A desktop test with Linda or Orca is needed for live speech, focus order, and file selection.

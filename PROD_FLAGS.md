# Production flags

One row per flag. Only the row below is listed so far; the other flags in `config/settings/base.py` have not been checked and added yet.

| Flag | What it turns on | Production value | Checked |
|---|---|---|---|
| `PROJECT_CHAT_TENANT_IDS` | The group chat inside a shared project, and its pushes. Checked against the person who created the project, so a project is on or off for everyone in it. | unset (off for everyone) | 2026-12-23, from the code: the setting is not on `main` yet. Check the live value when it ships. |

## Turning `PROJECT_CHAT_TENANT_IDS` off again

To roll the project chat back, empty the setting. Nothing is lost: the messages stay and come back when it is turned on again.

Do not reverse the migrations `friends` 0027 and 0028 to roll back. Once a project chat exists, older code does not know that kind of thread and shows people a chat without a name.

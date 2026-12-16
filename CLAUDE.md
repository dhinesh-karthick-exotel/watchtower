# Rules for Claude in this repo

- Never `git push`, commit to `main`, or change anything in production (the VM, the deployed app, a shared database) without asking the user in chat first and getting a clear yes. Each yes covers one push or change only.
- Local edits and running tests are fine without asking.
- Ask before adding anything not in the spec. Keep the code simple.

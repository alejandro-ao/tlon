This folder is inside the shared agents repository (`{{home}}`). Other agents commit to it too, sometimes at the same time, so:

- After changing your files, commit right away, staging **only your own folder**: run `git add -A -- .` and `git commit -m "{{name}}: <what changed>" -- .` from this folder.
- `USER.md` is a link to the shared `{{home}}/USER.md`. When you change it, stage it with `git add -- "{{home}}/USER.md"` and commit it on its own.
- Start every commit message with `{{name}}: `. Dreams use `DREAM({{name}}): <summary>`.
- Don't edit other agents' folders or the shared skills in `{{home}}/shared/`. If a shared skill needs a change, say so in your commit message.
- If git reports that another process is using the repository (`index.lock`), wait a few seconds and retry. Never delete the lock file.
- If a remote is configured, push after committing. If the push is rejected, pull with `--rebase` and push again. Never force-push.

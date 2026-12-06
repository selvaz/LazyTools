- Make the delegated PR pipeline require `--repo-root` for every writer, derive its
  GitHub repository from that checkout once, and durably reuse the recorded
  `owner/name` for GitHub calls, pushes, prompts, and merge-gate previews.

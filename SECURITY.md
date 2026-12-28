# Security policy

## Reporting a vulnerability

Report suspected security vulnerabilities to [security@craigdevjohnson.com](mailto:security@craigdevjohnson.com).

Include the affected commit or version, a description of the issue and its impact, and reproduction steps or a minimal proof of concept. Omit live credentials and personal data from the report.

Keep vulnerability details private while a fix or mitigation is coordinated with the maintainer. Do not publish sensitive details in public issues or pull requests.

## If a secret reaches GitHub

1. Revoke or rotate the exposed credential at its provider immediately. Update its consumers and confirm the old value no longer works.
2. Notify the maintainer privately with the affected commit and path. Leave the value out of messages, issues, pull requests, and logs. Check the provider's audit logs for unexpected use.
3. Remove the value from the working tree and run `.tools/bin/task check`. A new commit leaves the original value in history.
4. Coordinate any [history cleanup](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository) with the maintainer. Account for branches, forks, clones, and cached pull request views. Rerun the full-history `Secret scan` after cleanup. Keep the old credential revoked.

# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately, through GitHub's private vulnerability reporting on this
repository: open the **Security** tab and choose **Report a vulnerability**. Do not open a public issue,
pull request or discussion for a vulnerability.

Include what is affected (file, route or setting), how to reproduce it, and what an attacker gains. Use
synthetic data: never send real links, tokens, passwords or provider keys.

## Scope

In scope:

- the inbox service and image (`inbox/`), including its HTTP routes, sign-in, destination vetting, the
  relay, and file handling in the staging and library folders;
- the engine image (`engine/`): the patch, the entry point and the health probe;
- the Bash client (`cli/`) and the stream decoder it shares with the page;
- the example in `examples/compose/`, where it would lead someone who follows it into an unsafe setup.

Out of scope:

- vulnerabilities in third-party software (Python, aria2 upstream, ffmpeg, Alpine packages, the provider's
  service) that this project does not change: report those to their maintainers. A way in which this
  project's use of them makes things worse is in scope;
- deployments that disable the documented protections, for example exposing the inbox without a TLS
  gateway or running without the egress filter;
- denial of service that needs access to the trusted gateway itself.

Only the latest commit on the default branch is supported: a fix is made there and reaches the next release;
earlier releases are not patched.

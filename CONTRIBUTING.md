# Contributing

Thank you for helping. Issues and pull requests are welcome in English or Russian.

## Before you write code

- For a bug, open an issue with the steps and the output of `tg-folder doctor NAME`.
- For a new feature, open an issue first. The project stays small on purpose: it only reads, uses one folder per instance, and runs on your machine.
- Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md).

**Never put real data anywhere**: no chat texts, names of people or companies, session files, bot tokens or API hashes. This applies to issues, tests, screenshots and commit messages.

## Make a change

```sh
make develop
make lint-ci test-ci
```

- Tests use invented data and never contact Telegram.
- A change of behaviour needs a test that fails without it.
- If users notice the change, update the page in `docs/en` **and** `docs/ru`, and add a line to [CHANGELOG.md](CHANGELOG.md). Check the site with `make docs-build`.
- If you write only one of the two languages, say so in the pull request.

The structure of the code and the rules that must not break are described on the [development page](docs/en/development.md).

By contributing you agree that your work is published under the [MIT license](LICENSE).

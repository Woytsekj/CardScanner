# Contributing to CardScanner

Thanks for taking the time to improve CardScanner. The project includes a Flask web application, database and pricing services, a Linux desktop scanner, and an Android-friendly scanner PWA. Please make it clear which part of the project your change affects.

## Before you start

- Check existing issues and pull requests for related work.
- For a substantial feature or a change to data storage, authentication, scanner APIs, or migrations, open an issue first so the approach can be discussed before you spend time implementing it.
- Small fixes and documentation improvements can generally go straight to a pull request.
- By participating, you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Development workflow

1. Fork the repository, or create a feature branch from \`main\` if you have write access.
2. Keep changes focused. Web application code belongs in the relevant application directories; desktop scanner code belongs in \`scanner-client/\`; PostgreSQL-specific modules, migrations, and operational documentation belong in \`postgres/\`.
3. Do not commit local configuration, generated data, caches, logs, database files, backups, or credentials.
4. Run the relevant tests and checks described below.
5. Open a pull request targeting \`main\`. Explain the problem, the change, how it was tested, and any migration or operational impact.

Use a descriptive branch name, such as \`fix/deck-price-display\` or \`feature/scanner-improvement\`.

## Local testing

Use an isolated development environment and synthetic or copied test data. Never point development or test commands at a live collection database.

For the web application, install the project requirements in a virtual environment, then run the regression suite from the repository root:

    python -m pip install -r requirements.txt
    python -m unittest discover -s tests -t . -p 'test_*.py' -v

For the desktop scanner's server-data synchronization tests:

    python -m unittest discover -s scanner-client/tests -p 'test_server_data_sync.py' -v

The web Docker test workflow also checks selected JavaScript files, compiles selected Python modules, builds the web and PostgreSQL backup images, and runs container-level authentication, CSRF, and health checks. Relevant GitHub Actions checks should pass before a pull request is merged.

For PostgreSQL changes, follow [PostgreSQL development environment](postgres/docs/POSTGRES_DEVELOPMENT.md). Use only the disposable development database configured for that procedure. The PostgreSQL integration tests can be run with:

    python -m unittest discover -s tests -p 'test_postgres*.py' -v

Do not run migrations, test fixtures, importers, or cleanup scripts against production.

## Changes involving data or migrations

CardScanner manages collection ownership, locations, decks, pricing observations, and scanner activity. Changes to these areas can affect user data.

- Preserve existing data and behavior unless the change explicitly requires otherwise.
- Test schema changes and migrations against a disposable database or a verified test copy.
- Explain migration order, compatibility considerations, and rollback or recovery steps in the pull request.
- Do not include real collection exports, customer/friend data, database snapshots, or production logs in commits or public issues.
- Do not change production deployment configuration as part of unrelated development work.

## Security and configuration

Never commit \`.env\`, \`.env.postgres\`, scanner configuration files containing real values, API keys, passwords, session cookies, access tokens, private keys, or database connection strings.

Use the supplied example configuration files with placeholder values. If a change introduces a new setting, document it and update the relevant example file without adding a real secret.

For a suspected security vulnerability, follow [SECURITY.md](SECURITY.md). Do not open a public issue containing exploit details or sensitive information.

## Pull request expectations

A useful pull request includes:

- A concise explanation of the problem and the intended behavior.
- The affected area: web application, desktop scanner, mobile PWA, pricing, database, or deployment.
- Tests run and their results. Be explicit about checks you could not run.
- Screenshots or a short recording for visible UI changes, using test data only.
- Notes about schema changes, new environment variables, data migrations, or operational impact.

Keep unrelated formatting, refactoring, and generated-file changes out of a focused fix where practical. Be prepared to revise a contribution based on review feedback.

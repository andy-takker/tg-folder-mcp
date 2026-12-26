VENV = .venv/bin

develop: ##@Develop Create the virtual environment
	uv sync --locked --all-extras

install: ##@Develop Install the tg-folder command for the current user
	uv tool install --reinstall --python 3.14 ".[telegram,bot]"

lint-ci: ruff mypy lint-imports ##@Linting Run all linters

ruff: ##@Linting Check style and formatting
	$(VENV)/ruff check .
	$(VENV)/ruff format --check .

ruff-format: ##@Linting Fix style and formatting
	$(VENV)/ruff check --fix .
	$(VENV)/ruff format .

mypy: ##@Linting Check types
	$(VENV)/mypy

lint-imports: ##@Linting Check the direction of imports between layers
	$(VENV)/lint-imports

test-ci: ##@Test Run the tests
	$(VENV)/pytest

test-docker: ##@Test Build and check the container images
	$(VENV)/pytest -m docker

.PHONY: develop install lint-ci ruff ruff-format mypy lint-imports test-ci test-docker

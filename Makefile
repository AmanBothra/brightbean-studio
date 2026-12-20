.PHONY: help setup dev server worker tailwind css test test-cov lint format typecheck migrate migrations

help: ## List available commands
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

setup: ## Install dependencies and migrate a configured PostgreSQL database
	@test -f .env || (echo "Configure .env using .env.example and the README first." && exit 1)
	python -m pip install -r requirements.txt
	python -m pip check
	cd theme/static_src && npm ci && npm run build
	python manage.py check
	python manage.py migrate

dev: ## Show the commands to run in separate terminals
	@echo "make server    - Django development server"
	@echo "make worker    - Background task worker"
	@echo "make tailwind  - Optional Tailwind CSS watcher"

server: ## Start the development server
	python manage.py runserver

worker: ## Start the Studio background worker
	python manage.py run_studio_worker

tailwind: ## Watch templates for Tailwind CSS changes
	cd theme/static_src && npm run start

css: ## Build the Tailwind stylesheet
	cd theme/static_src && npm run build

migrate: ## Run database migrations
	python manage.py migrate

migrations: ## Create new migrations
	python manage.py makemigrations

test: ## Run tests
	python -m pytest

test-cov: ## Run tests with coverage
	python -m pytest --cov=apps --cov-report=term-missing

lint: ## Run linter and format check
	ruff check .
	ruff format --check .

format: ## Auto-fix lint issues and format
	ruff check --fix .
	ruff format .

typecheck: ## Run mypy type checker
	mypy apps/ config/ providers/ tests/ --ignore-missing-imports

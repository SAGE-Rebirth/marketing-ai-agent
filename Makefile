.DEFAULT_GOAL := help
.PHONY: help up demo test eval deploy down clean

help:    ## Show available commands
	@echo "Usage: make <command>"
	@echo
	@awk -F ':.*## ' '/^[a-zA-Z_-]+:.*## / {printf "  %-8s %s\n", $$1, $$2}' $(firstword $(MAKEFILE_LIST))

up:      ## Start everything (mock mode by default)
	@./scripts/init-env.sh
	docker compose build
	docker compose up -d --wait --remove-orphans
	@echo "App http://localhost:8080  Grafana :3000  Traces :16686  Swarms :8233   (keys are in .env)"

demo:    ## Make sample videos end to end
	uv run python scripts/demo.py

test:    ## Lint, types and tests
	uv run ruff check .
	uv run mypy src/shortforge
	uv run pytest -q

eval:    ## Quality gate
	@./scripts/init-env.sh
	uv run python evals/run.py --self-test
	uv run python evals/run.py
	uv run python evals/layers.py --self-test
	uv run python evals/layers.py

deploy:  ## Deploy to the current kubectl context (see docs/workflow.md first)
	kubectl apply -k deploy/k8s

down:    ## Stop everything; data is kept
	docker compose down

clean:   ## Remove containers, images and volumes; all data is deleted
	@printf "This permanently deletes all project data (database, videos, metrics). Continue? [y/N] "; \
	read -r answer; case "$$answer" in y|Y|yes) ;; *) echo "Cancelled."; exit 1;; esac
	@./scripts/init-env.sh
	docker compose --profile '*' down --volumes --rmi all --remove-orphans

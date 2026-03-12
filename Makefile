# Aizex MCP Makefile

.PHONY: install dev-install test test-all run clean

# Default target
all: install

# Install production dependencies
install:
	@echo "Installing production dependencies..."
	pip install -e .

# Install development dependencies
dev-install:
	@echo "Installing development dependencies..."
	pip install -e ".[dev]"

# Run tests
test:
	@echo "Running tests..."
	python -m pytest tests/ -v

# Run specific test file
test-%:
	@echo "Running test: $*"
	python -m pytest tests/test_$*.py -v

# Run all tests with coverage
test-all:
	@echo "Running all tests with coverage..."
	python -m pytest tests/ -v --cov=src --cov-report=term-missing

# Run the MCP server
run:
	@echo "Starting Aizex MCP server..."
	uvicorn src.mcp_server.server:app --host 0.0.0.0 --port 8000 --reload

# Clean build artifacts
clean:
	@echo "Cleaning build artifacts..."
	rm -rf build/
	rm -rf dist/
	rm -rf *.egg-info/
	rm -rf .pytest_cache/
	rm -rf __pycache__/
	rm -rf src/__pycache__/
	rm -rf src/*/__pycache__/
	rm -rf tests/__pycache__/
	find . -name "*.pyc" -delete
	find . -name "*.pyo" -delete
	find . -name "*~" -delete

# Format code with black
format:
	@echo "Formatting code with black..."
	black src/ tests/

# Lint code with ruff
lint:
	@echo "Linting code with ruff..."
	ruff check src/ tests/

# Type checking with mypy
type-check:
	@echo "Running type checking with mypy..."
	mypy src/

# Install playwright browsers
install-playwright:
	@echo "Installing Playwright browsers..."
	python -m playwright install

# Create directories for browser data
setup-dirs:
	@echo "Creating browser data directories..."
	mkdir -p /srv/aizex/profile
	mkdir -p /srv/aizex/downloads
	mkdir -p /srv/aizex/artifacts

# Help target
help:
	@echo "Available targets:"
	@echo "  install        - Install production dependencies"
	@echo "  dev-install    - Install development dependencies"
	@echo "  test           - Run all tests"
	@echo "  test-<name>    - Run specific test file (e.g., test-state_machine)"
	@echo "  test-all       - Run all tests with coverage"
	@echo "  run            - Start the MCP server"
	@echo "  clean          - Clean build artifacts"
	@echo "  format         - Format code with black"
	@echo "  lint           - Lint code with ruff"
	@echo "  type-check     - Type checking with mypy"
	@echo "  install-playwright - Install Playwright browsers"
	@echo "  setup-dirs     - Create browser data directories"
	@echo "  help           - Show this help message"
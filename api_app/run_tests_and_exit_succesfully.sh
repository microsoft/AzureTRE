#!/bin/bash

# Remove any previously run failed flag
rm -f ../test-results/pytest_api*
mkdir -p ../test-results

# Run tests and collect coverage
if ! python -m pytest \
  --junit-xml ../test-results/pytest_api_unit.xml \
  --cov=api --cov=auth --cov=core --cov=db --cov=event_grid --cov=models --cov=resources --cov=service_bus --cov=services \
  --cov-report=term-missing \
  --cov-report=xml:../test-results/coverage_api.xml \
  --ignore e2e_tests \
  -W ignore::pytest.PytestUnraisableExceptionWarning \
  -W ignore::DeprecationWarning; then
  touch ../test-results/pytest_api_unit_failed
fi

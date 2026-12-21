PYTHON ?= python3

test:
	$(PYTHON) -m unittest discover -s $(CURDIR) -p 'test_*.py'

install:
	$(PYTHON) install.py

.PHONY: test install

PYTHON ?= python3

test:
	PYTHONPATH=$(CURDIR) $(PYTHON) -m unittest discover -s tests

install:
	$(PYTHON) install.py

.PHONY: test install

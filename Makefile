.PHONY: test demo card-demo card-test run
test:
	python3 -m unittest
demo:
	python3 -m service demo
card-demo:
	python3 -m service demo --scenario fixtures/card-trial.json
card-test:
	python3 -m unittest tests.test_card_trial -v
run:
	python3 -m service serve

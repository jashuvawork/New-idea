"""HARE — HVN + Absorption Reversal Engine (research / shadow only).

Order-flow strategy research inspired by HVN-profile + heavy-absorption reversal
methods, adapted to buy-only NIFTY / SENSEX index options:

* ``profile``     volume-at-price profiles, POC / value area, HVN / LVN zones (causal)
* ``bars``        one-minute bars per contract from the premium tape, footprint and depth
* ``underlying``  index / futures state and a causal session regime
* ``absorption``  heavy-absorption detection with an explicit evidence tier
* ``lifecycle``   base state machine with timestamped, evidence-carrying transitions
* ``setups``      four independent setups (accumulation, V-reversal, sweep, continuation)
* ``scoring``     explainable 100-point entry score with hard vetoes
* ``risk``        structural stops, targets, Indian F&O costs, risk-based lot sizing
* ``exits``       independent exit-model simulation on the same entry
* ``engine``      orchestration used identically by live shadow and historical replay
* ``runtime``     bounded background worker for the live shadow (never orders)

Nothing in this package places, modifies or blocks orders or production rankings.
"""

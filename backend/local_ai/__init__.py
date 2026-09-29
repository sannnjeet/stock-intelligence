"""Optional local AI (spec section 25, Phase 10).

Off by default. When on, a local Ollama model helps only with the cases the
deterministic pipeline could not settle, and every answer is checked by
deterministic guards before anything changes. See service.py.
"""

"""Failures shared by replay and cache reconstruction."""


class Divergence(Exception):
    """Observed feedback or a decision differs from the frozen trajectory."""

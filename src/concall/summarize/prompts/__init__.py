"""Versioned prompts. Changing a prompt's wording means bumping its VERSION: the version is
recorded in every summary's provenance and is part of the map-step cache key, so old cached
notes are never mixed with notes from a new prompt."""

from concall.summarize.prompts import extract_notes, write_summary

PROMPT_VERSIONS = {"map": extract_notes.VERSION, "reduce": write_summary.VERSION}

__all__ = ["PROMPT_VERSIONS", "extract_notes", "write_summary"]

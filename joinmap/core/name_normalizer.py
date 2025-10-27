"""
Column name normalizer with optional LLM assistance.

This module normalizes column names and computes similarity scores, optionally
using Gemini to propose synonym clusters for better matching.
"""

import json
import logging
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from google import genai

logger = logging.getLogger(__name__)


class NameNormalizer:
    """
    Normalizes column names and computes similarity scores.

    Can optionally use Gemini LLM to propose synonym clusters for improved matching.
    """

    # Common stopwords in column names
    STOPWORDS = {"id", "key", "code", "num", "number", "ref", "reference"}

    # Common suffixes/prefixes
    COMMON_AFFIXES = {"_id", "_key", "_code", "_num", "_no", "id_", "key_"}

    def __init__(self, config: Dict, output_dir: Optional[str] = None):
        """
        Initialize the name normalizer.

        Args:
            config: Configuration dictionary with llm settings
            output_dir: Optional directory to save LLM prompts/responses
        """
        self.config = config
        self.llm_enabled = config.get("llm", {}).get("enabled", True)
        self.save_prompts = config.get("llm", {}).get("save_prompts", True)
        self.output_dir = output_dir

        self.client = None
        if self.llm_enabled:
            self._initialize_llm()

        # Cache for normalized names
        self._normalized_cache: Dict[str, str] = {}
        # Cache for synonym clusters
        self._synonym_clusters: Dict[str, Set[str]] = {}

    def _initialize_llm(self):
        """Initialize Gemini client."""
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            logger.warning("GEMINI_API_KEY not set, LLM assistance disabled")
            self.llm_enabled = False
            return

        try:
            self.client = genai.Client(api_key=api_key)
            logger.info("Gemini client initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize Gemini client: {e}")
            self.llm_enabled = False

    def normalize(self, column_name: str) -> str:
        """
        Normalize a column name.

        Steps:
        1. Lowercase
        2. Strip punctuation (except underscores)
        3. Split on underscores and camelCase
        4. Remove stopwords
        5. Singularize (simple heuristic)
        6. Join tokens

        Args:
            column_name: Original column name

        Returns:
            Normalized column name
        """
        if column_name in self._normalized_cache:
            return self._normalized_cache[column_name]

        # Lowercase
        name = column_name.lower()

        # Split on underscores and camelCase
        tokens = self._tokenize(name)

        # Remove stopwords (but keep if it's the only token)
        if len(tokens) > 1:
            tokens = [t for t in tokens if t not in self.STOPWORDS]

        # Singularize (simple heuristic)
        tokens = [self._singularize(t) for t in tokens]

        # Join
        normalized = "_".join(tokens)

        self._normalized_cache[column_name] = normalized
        return normalized

    def _tokenize(self, name: str) -> List[str]:
        """
        Tokenize a column name by splitting on underscores and camelCase.

        Args:
            name: Column name

        Returns:
            List of tokens
        """
        # First, split on underscores
        parts = name.split("_")

        # Then split camelCase
        tokens = []
        for part in parts:
            # Insert spaces before uppercase letters (camelCase)
            spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", part)
            # Split on spaces and filter empty
            subtokens = [t.strip().lower() for t in spaced.split() if t.strip()]
            tokens.extend(subtokens)

        # Remove empty tokens and non-alphanumeric
        tokens = [re.sub(r"[^a-z0-9]", "", t) for t in tokens if t]
        return [t for t in tokens if t]

    def _singularize(self, word: str) -> str:
        """
        Simple singularization heuristic.

        Args:
            word: Word to singularize

        Returns:
            Singularized word
        """
        if len(word) <= 2:
            return word

        # Simple rules
        if word.endswith("ies"):
            return word[:-3] + "y"
        elif word.endswith("es") and len(word) > 3:
            return word[:-2]
        elif word.endswith("s") and not word.endswith("ss"):
            return word[:-1]

        return word

    def compute_similarity(self, name1: str, name2: str) -> float:
        """
        Compute similarity score between two column names.

        Uses normalized edit distance (Levenshtein).

        Args:
            name1: First column name
            name2: Second column name

        Returns:
            Similarity score in [0, 1], where 1 is identical
        """
        norm1 = self.normalize(name1)
        norm2 = self.normalize(name2)

        if norm1 == norm2:
            return 1.0

        # Check if one is substring of other
        if norm1 in norm2 or norm2 in norm1:
            return 0.8

        # Compute edit distance
        distance = self._levenshtein_distance(norm1, norm2)
        max_len = max(len(norm1), len(norm2))

        if max_len == 0:
            return 0.0

        # Normalize to [0, 1]
        similarity = 1.0 - (distance / max_len)
        return max(0.0, similarity)

    def _levenshtein_distance(self, s1: str, s2: str) -> int:
        """
        Compute Levenshtein edit distance between two strings.

        Args:
            s1: First string
            s2: Second string

        Returns:
            Edit distance
        """
        if len(s1) < len(s2):
            return self._levenshtein_distance(s2, s1)

        if len(s2) == 0:
            return len(s1)

        previous_row = range(len(s2) + 1)
        for i, c1 in enumerate(s1):
            current_row = [i + 1]
            for j, c2 in enumerate(s2):
                insertions = previous_row[j + 1] + 1
                deletions = current_row[j] + 1
                substitutions = previous_row[j] + (c1 != c2)
                current_row.append(min(insertions, deletions, substitutions))
            previous_row = current_row

        return previous_row[-1]

    def propose_synonym_clusters(self, column_names: List[str]) -> Dict[str, Set[str]]:
        """
        Use Gemini to propose synonym clusters for column names.

        This helps identify columns that might represent the same concept
        even with different naming conventions (e.g., cust_id, customer_id, customerid).

        Args:
            column_names: List of all column names

        Returns:
            Dictionary mapping canonical name -> set of synonyms
        """
        if not self.llm_enabled or not self.client:
            logger.warning("LLM not enabled, skipping synonym clustering")
            return {}

        # Limit to reasonable number of columns
        if len(column_names) > 500:
            logger.warning(f"Too many columns ({len(column_names)}), sampling 500 for LLM")
            import random
            column_names = random.sample(column_names, 500)

        prompt = self._build_synonym_prompt(column_names)

        try:
            logger.info("Calling Gemini to propose synonym clusters...")
            response = self.client.models.generate_content(
                model=self.config.get("llm", {}).get("model", "gemini-2.0-flash-001"),
                contents=prompt,
                config={
                    "temperature": self.config.get("llm", {}).get("temperature", 0.0),
                    "max_output_tokens": self.config.get("llm", {}).get("max_tokens", 2000)
                }
            )

            result_text = response.text

            # Save prompt and response if configured
            if self.save_prompts and self.output_dir:
                self._save_llm_interaction(prompt, result_text, "synonym_clusters")

            # Parse JSON response
            clusters = self._parse_synonym_response(result_text)
            self._synonym_clusters = clusters

            logger.info(f"Gemini proposed {len(clusters)} synonym clusters")
            return clusters

        except Exception as e:
            logger.error(f"Failed to get synonym clusters from Gemini: {e}")
            return {}

    def _build_synonym_prompt(self, column_names: List[str]) -> str:
        """Build prompt for synonym clustering."""
        columns_str = "\n".join([f"- {name}" for name in sorted(set(column_names))])

        prompt = f"""You are analyzing column names from a relational database to identify potential synonyms
- columns that likely refer to the same concept despite different naming conventions.

Here are the column names:

{columns_str}

Please identify groups of column names that are likely synonyms (e.g., "cust_id", "customer_id", "customerid").

Return your answer as a JSON array of objects, where each object has:
- "canonical": the most representative name in the group
- "synonyms": an array of all names in the group (including the canonical)

Only include groups with 2+ members. Focus on high-confidence matches.

Example format:
[
  {{"canonical": "customer_id", "synonyms": ["customer_id", "cust_id", "customerid"]}},
  {{"canonical": "order_id", "synonyms": ["order_id", "orderid", "order_number"]}}
]

Your response:"""

        return prompt

    def _parse_synonym_response(self, response_text: str) -> Dict[str, Set[str]]:
        """Parse JSON response from LLM."""
        try:
            # Extract JSON from markdown code blocks if present
            if "```json" in response_text:
                json_match = re.search(r"```json\s*(\[.*?\])\s*```", response_text, re.DOTALL)
                if json_match:
                    response_text = json_match.group(1)
            elif "```" in response_text:
                json_match = re.search(r"```\s*(\[.*?\])\s*```", response_text, re.DOTALL)
                if json_match:
                    response_text = json_match.group(1)

            clusters_list = json.loads(response_text)

            clusters = {}
            for cluster in clusters_list:
                canonical = cluster.get("canonical", "")
                synonyms = cluster.get("synonyms", [])
                if canonical and len(synonyms) >= 2:
                    clusters[canonical] = set(synonyms)

            return clusters

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse LLM response as JSON: {e}")
            logger.debug(f"Response text: {response_text[:500]}")
            return {}

    def _save_llm_interaction(self, prompt: str, response: str, name: str):
        """Save LLM prompt and response to file for audit."""
        if not self.output_dir:
            return

        prompts_dir = Path(self.output_dir) / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)

        # Save prompt
        prompt_path = prompts_dir / f"{name}_prompt.txt"
        with open(prompt_path, "w") as f:
            f.write(prompt)

        # Save response
        response_path = prompts_dir / f"{name}_response.txt"
        with open(response_path, "w") as f:
            f.write(response)

        logger.debug(f"Saved LLM interaction to {prompts_dir}")

    def are_synonyms(self, name1: str, name2: str) -> bool:
        """
        Check if two column names are synonyms based on LLM clusters.

        Args:
            name1: First column name
            name2: Second column name

        Returns:
            True if names are in the same synonym cluster
        """
        for synonyms in self._synonym_clusters.values():
            if name1 in synonyms and name2 in synonyms:
                return True
        return False

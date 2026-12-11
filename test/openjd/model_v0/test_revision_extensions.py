# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

import pytest

from openjd.model import RevisionExtensions, SpecificationRevision
from openjd.model.v2023_09 import ModelParsingContext


class TestRevisionExtensions:
    def test_extensions_keyword_sets_extensions(self) -> None:
        # WHEN
        rev_ext = RevisionExtensions(
            spec_rev=SpecificationRevision.v2023_09, extensions=["EXPR", "TASK_CHUNKING"]
        )

        # THEN
        assert rev_ext.spec_rev == SpecificationRevision.v2023_09
        assert rev_ext.extensions == {"EXPR", "TASK_CHUNKING"}

    def test_extensions_none_is_empty_set(self) -> None:
        # WHEN
        rev_ext = RevisionExtensions(spec_rev=SpecificationRevision.v2023_09, extensions=None)

        # THEN
        assert rev_ext.extensions == set()

    def test_supported_extensions_keyword_is_rejected(self) -> None:
        # The keyword was renamed to match the `extensions` attribute.
        with pytest.raises(TypeError, match="supported_extensions"):
            RevisionExtensions(  # type: ignore[call-arg]
                spec_rev=SpecificationRevision.v2023_09, supported_extensions=["EXPR"]
            )

    def test_parsing_context_passes_extensions_through(self) -> None:
        # WHEN
        context = ModelParsingContext(supported_extensions=["EXPR"])

        # THEN
        assert context.revision_extensions.extensions == {"EXPR"}

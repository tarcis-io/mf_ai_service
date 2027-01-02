"""Schemas for the ``/info`` endpoint — service and engine identity.

The response pairs two identically-shaped blocks, one per component. Each is a
:class:`ComponentInfo`, populated straight from a component's identity object —
the service's :class:`~mf_ai_service.core.identity.ServiceIdentity` or the engine's
own ``mf_ai_engine.metadata`` — via ``from_attributes``, so both map through one
model.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ComponentInfo(BaseModel):
    """Identity of one component (the service or the engine)."""

    # Populated from a ServiceIdentity dataclass or the engine's metadata object —
    # both expose these attributes by the same names — so a new field flows through
    # without a hand-written copy to keep in sync.
    model_config = ConfigDict(from_attributes=True)

    name: str = Field(
        description="Distribution name.", examples=["mf_ai_service"]
    )
    display_name: str = Field(
        description="Human-facing name.", examples=["MassFlow AI Service"]
    )
    version: str = Field(description="Version string.", examples=["0.1.0"])
    description: str = Field(
        description="One-line summary.",
        examples=[
            "A FastAPI service for metabolomics batch processing powered by the "
            "MassFlow AI Engine."
        ],
    )
    author: str = Field(
        description="Primary author.", examples=["Tarcisio Oliveira"]
    )
    author_email: str = Field(
        description="Primary author's email.", examples=["t@rcis.io"]
    )
    repository: str = Field(
        description="Source repository URL.",
        examples=["https://github.com/tarcis-io/mf_ai_service"],
    )
    keywords: list[str] = Field(
        description="Descriptive keywords.",
        examples=[["mzmine", "gnps", "metabolomics", "service"]],
    )


class InfoResponse(BaseModel):
    """The ``GET /info`` payload: the service's and the engine's identity."""

    mf_ai_service: ComponentInfo = Field(
        description="The service's own identity."
    )
    mf_ai_engine: ComponentInfo = Field(
        description="The mf_ai_engine core engine's identity."
    )


__all__ = ["ComponentInfo", "InfoResponse"]

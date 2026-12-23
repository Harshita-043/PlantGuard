
"""
Model Registry & Readiness Reporting for PlantGuard AI.

Responsibilities:
1. Artifact inventory validation and discovery.
2. Adapter registration and retrieval.
3. Health and readiness reporting for pipeline components.
4. Support for lazy, sequential model loading.
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from app.ml.device import device_manager
from app.ml.interfaces.adapter import (
    BaseModelAdapter,
    EvaluationStatus,
    ModelLoadingStatus,
)
from app.ml.variants import is_git_lfs_pointer


logger = logging.getLogger(__name__)


# Maps service adapter keys to authoritative manifest model IDs.
REGISTRY_MODEL_IDS = {
    "leaf_instance_segmentation": "sam2_hiera_base_plus",
    "mobile_sam_instance_segmentation": "mobile_sam_vit_t",
    "leaf_filter": "dinov2_vits14_leaf_filter",
    "disease_classifier": "dinov2_vitb14_classifier",
    "disease_segmentation": "segformer_b0_plantseg",
}


@dataclass(frozen=True)
class ArtifactDescriptor:
    """Discovered on-disk artifact record."""

    name: str
    relative_path: str
    resolved_path: Optional[Path]
    size_bytes: int
    is_valid: bool
    format_type: str
    metadata: Dict[str, Any]


class ModelRegistry:
    """
    Central registry for machine learning models and pipelines.

    The registry discovers and validates artifacts without loading
    model tensors. Actual model loading is handled by adapters.
    """

    def __init__(self, workspace_root: Optional[Path] = None):
        self.workspace_root = (
            Path(workspace_root).resolve()
            if workspace_root
            else self._locate_workspace_root()
        )

        self._adapters: Dict[str, BaseModelAdapter] = {}
        self._artifacts_cache: Optional[
            Dict[str, ArtifactDescriptor]
        ] = None

        logger.info(
            "Initialized ModelRegistry at root: %s",
            self.workspace_root,
        )

    def _locate_workspace_root(self) -> Path:
        """Dynamically detect the project workspace root."""

        current = Path.cwd().resolve()

        candidates = [
            current,
            current.parent,
            Path(__file__).resolve().parents[3],
        ]

        for candidate in candidates:
            if (
                (candidate / "artifacts").exists()
                or (candidate / "outputs").exists()
            ):
                return candidate

        return current

    def get_artifact_inventory(
        self,
        force_refresh: bool = False,
    ) -> Dict[str, ArtifactDescriptor]:
        """
        Build artifact inventory from the authoritative model manifest.

        Checks artifact availability and SHA-256 without loading
        model tensors.

        Runtime variant selection remains the responsibility of variants.py.
        """

        if self._artifacts_cache is not None and not force_refresh:
            return self._artifacts_cache

        root = self.workspace_root.resolve()
        manifest_path = root / "artifacts" / "model_manifest.json"

        if not manifest_path.is_file():
            logger.error(
                "Model manifest not found: %s",
                manifest_path,
            )
            self._artifacts_cache = {}
            return self._artifacts_cache

        try:
            manifest = json.loads(
                manifest_path.read_text(encoding="utf-8")
            )

        except (OSError, json.JSONDecodeError):
            logger.exception("Unable to read model manifest")
            self._artifacts_cache = {}
            return self._artifacts_cache

        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != "1.0.0"
            or not isinstance(manifest.get("models"), dict)
        ):
            logger.error(
                "Unsupported or invalid model manifest schema"
            )
            self._artifacts_cache = {}
            return self._artifacts_cache

        inventory: Dict[str, ArtifactDescriptor] = {}

        for registry_key, model_id in REGISTRY_MODEL_IDS.items():

            model = manifest["models"].get(model_id)

            if not isinstance(model, dict):
                logger.warning(
                    "Model missing from manifest: %s",
                    model_id,
                )
                continue

            original = model.get("original_checkpoint")

            if not isinstance(original, dict):
                logger.warning(
                    "Original checkpoint missing: %s",
                    model_id,
                )
                continue

            relative_path = original.get("path")

            if (
                not isinstance(relative_path, str)
                or not relative_path
            ):
                logger.warning(
                    "Invalid checkpoint path: %s",
                    model_id,
                )
                continue

            resolved_path = (root / relative_path).resolve()

            # Prevent paths from escaping the project workspace.
            if not resolved_path.is_relative_to(root):
                logger.error(
                    "Artifact path escapes workspace: %s",
                    relative_path,
                )
                continue

            exists = resolved_path.is_file()

            is_pointer = (
                exists and is_git_lfs_pointer(resolved_path)
            )

            available = exists and not is_pointer

            size_bytes = (
                resolved_path.stat().st_size
                if available
                else 0
            )

            expected_hash = original.get("sha256")
            is_valid = False

            if (
                available
                and isinstance(expected_hash, str)
                and expected_hash
            ):
                digest = hashlib.sha256()

                with resolved_path.open("rb") as stream:
                    for chunk in iter(
                        lambda: stream.read(8 * 1024 * 1024),
                        b"",
                    ):
                        digest.update(chunk)

                is_valid = (
                    digest.hexdigest().lower()
                    == expected_hash.lower()
                )

            variants = model.get("variants", [])

            if not isinstance(variants, list):
                variants = []

            variant_metadata = []

            for variant in variants:
                if not isinstance(variant, dict):
                    continue

                validation = variant.get("validation")

                if not isinstance(validation, dict):
                    validation = {}

                variant_metadata.append(
                    {
                        "variant_id": variant.get("variant_id"),
                        "path": variant.get("path"),
                        "kind": variant.get("kind"),
                        "backend": variant.get("backend"),
                        "precision": variant.get("precision"),
                        "validation_status": validation.get(
                            "status"
                        ),
                    }
                )

            inventory[registry_key] = ArtifactDescriptor(
                name=model.get("display_name", model_id),
                relative_path=relative_path,
                resolved_path=(
                    resolved_path if available else None
                ),
                size_bytes=size_bytes,
                is_valid=is_valid,
                format_type=(
                    resolved_path.suffix.lstrip(".").lower()
                ),
                metadata={
                    "model_id": model_id,
                    "architecture": model.get("architecture"),
                    "num_classes": 38 if model_id == "dinov2_vitb14_classifier" else None,
                    "variants": variant_metadata,
                    "variant_count": len(variant_metadata),
                    "sha256_verified": is_valid,
                    "git_lfs_pointer": is_pointer,
                },
            )

        self._artifacts_cache = inventory

        return inventory

    def register_adapter(
        self,
        key: str,
        adapter: BaseModelAdapter,
    ) -> None:
        """Register a model adapter instance."""

        self._adapters[key] = adapter

        logger.info(
            "Registered adapter '%s' (%s)",
            key,
            adapter.name,
        )

    def get_adapter(
        self,
        key: str,
    ) -> Optional[BaseModelAdapter]:
        """Retrieve a registered adapter by key."""

        return self._adapters.get(key)

    def get_readiness_report(self) -> Dict[str, Any]:
        """
        Generate comprehensive health and readiness report.

        Models are loaded lazily, so UNLOADED is a valid state.
        Artifact readiness does not imply formal model validation.
        """

        inventory = self.get_artifact_inventory()
        hardware = device_manager.get_hardware_summary()

        torch_available = False
        torch_version = None

        try:
            import torch

            torch_available = True
            torch_version = torch.__version__

        except ImportError:
            pass

        components = {}

        for key, desc in inventory.items():

            adapter = self._adapters.get(key)

            loading_status = (
                getattr(
                    adapter,
                    "loading_status",
                    ModelLoadingStatus.UNLOADED,
                )
                if adapter
                else ModelLoadingStatus.UNLOADED
            )

            evaluation_status = (
                getattr(
                    adapter,
                    "evaluation_status",
                    EvaluationStatus.UNTESTED,
                )
                if adapter
                else EvaluationStatus.UNTESTED
            )

            components[key] = {
                "name": desc.name,
                "artifact_path": desc.relative_path,
                "artifact_exists": (
                    desc.resolved_path is not None
                ),
                "artifact_valid": desc.is_valid,
                "size_mb": round(
                    desc.size_bytes / (1024 * 1024),
                    2,
                ),
                "format": desc.format_type,
                "loading_status": getattr(
                    loading_status,
                    "value",
                    str(loading_status),
                ),
                "evaluation_status": getattr(
                    evaluation_status,
                    "value",
                    str(evaluation_status),
                ),
            }

        all_artifacts_present = (
            bool(components)
            and all(
                component["artifact_exists"]
                for component in components.values()
            )
        )

        all_artifacts_valid = (
            bool(components)
            and all(
                component["artifact_valid"]
                for component in components.values()
            )
        )

        loaded_count = sum(
            1
            for component in components.values()
            if component["loading_status"]
            == ModelLoadingStatus.READY.value
        )

        return {
            "status": (
                "ready"
                if all_artifacts_valid and torch_available
                else "degraded"
            ),
            "runtime_environment": {
                "python_runtime_torch_ready": torch_available,
                "torch_version": torch_version,
                "active_device": hardware["active_device"],
                "cuda_available": hardware["cuda_available"],
                "vivobook_cpu_mode": (
                    not hardware["cuda_available"]
                ),
            },
            "model_loading": {
                "loaded_count": loaded_count,
                "total_count": len(components),
                "lazy_loading_enabled": True,
            },
            "all_artifacts_present": all_artifacts_present,
            "all_artifacts_valid": all_artifacts_valid,
            "hardware": hardware,
            "components": components,
            "efficientnet_rule_enforced": True,
        }


# Singleton registry instance
model_registry = ModelRegistry()

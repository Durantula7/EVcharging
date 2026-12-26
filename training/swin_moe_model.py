"""82-channel FeatureFusionSwinMoEForecast model architecture contract (Role B / P4).

Architecture summary from course specification:
- Input tensor: [T, F, N_eff] with 82 channels (power 3 + pile 49 + vehicle 30)
- Backbone: Patch Embed -> Downsample Conv -> 24-layer Swin Encoder (window 8x8,
  embed 512, heads 4, DropPath 0.2, 4-expert Top-2 MoE at layers 5/11/17/23)
  -> Transposed Conv Decoder (dec=128) -> Linear head (pre_len x 82)
- Optimization: domain-wise masked MSE + MoE load-balancing aux loss, Adam lr=1e-3,
  batch=2, grad_accum=2, early stopping patience=10 (delta < 1e-6).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SwinMoEConfig:
    """Hyperparameters locked to the course Swin-MoE feature fusion architecture."""

    in_channels: int = 82
    power_channels: int = 3
    pile_channels: int = 49
    vehicle_channels: int = 30
    embed_dim: int = 512
    num_heads: int = 4
    window_size: int = 8
    depth: int = 24
    decoder_dim: int = 128
    moe_layers: tuple[int, ...] = (5, 11, 17, 23)
    num_experts: int = 4
    top_k: int = 2
    drop_path_rate: float = 0.2
    horizon: int = 1
    batch_size: int = 2
    grad_accum_steps: int = 2
    learning_rate: float = 1e-3
    max_epochs: int = 100
    early_stop_patience: int = 10


def train_swin_moe(config: SwinMoEConfig, checkpoint_dir: Path) -> Path:
    """Training entry point skeleton (Role B; requires optional `[forecast]` PyTorch deps)."""
    raise NotImplementedError(
        f"Swin-MoE training pipeline is owned by Role B. Config={config}, out={checkpoint_dir}"
    )


def run_inference_to_mysql(checkpoint_path: Path, config: SwinMoEConfig) -> int:
    """Run offline inference on test date and upsert `ads_forecast*` tables (Role B)."""
    raise NotImplementedError(
        f"Swin-MoE inference write-back is owned by Role B. Checkpoint={checkpoint_path}, horizon={config.horizon}"
    )

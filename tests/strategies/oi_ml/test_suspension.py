"""The standard image must refuse LightGBM even when it is locally importable."""
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from app.strategies.oi_ml import model, scoring, shadow_runner, training
from scripts.ml.train_oi_ce_scorer import main


@pytest.fixture
def provider(monkeypatch):
    fake = Mock()
    monkeypatch.setitem(sys.modules, "lightgbm", fake)
    monkeypatch.setattr(model, "_train_hist_gradient_boosting", fake.fallback)
    return fake


@pytest.mark.parametrize("objective", ["binary", "regression"])
def test_suspend_training_and_export_without_fallback(provider, tmp_path, objective):
    for train in (training.train_lightgbm, model.train_with_fallback):
        with pytest.raises(training.LightGbmDisabledError, match="temporarily disabled"):
            train([], objective=objective)
    target = tmp_path / "unused" / "model.txt"
    with pytest.raises(training.LightGbmDisabledError):
        training.save_lightgbm_model(provider, target)
    assert not target.parent.exists()
    assert not provider.mock_calls


@pytest.mark.parametrize("alias", ["lightgbm", "lgbm"])
def test_no_loading_scoring_or_constant_substitution(provider, tmp_path, alias):
    path = tmp_path / "missing"
    cfg = shadow_runner.OiMlShadowRunnerConfig(
        enabled=True, scorer_mode=alias, allow_constant_scorer=True,
        require_model_validation_report=False, lightgbm_classifier_path=str(path),
        lightgbm_feature_names_path=str(path),
    )
    with pytest.raises(training.LightGbmDisabledError):
        shadow_runner._build_scorer(cfg)
    with pytest.raises(training.LightGbmDisabledError):
        scoring.LightGbmOiMlScorer.from_artifacts(classifier_path=path, feature_names_path=path)
    loaded = scoring.LightGbmOiMlScorer(provider, ("feature",), provider)
    with pytest.raises(training.LightGbmDisabledError):
        loaded.score({"feature": 1})
    assert not provider.mock_calls


def test_cli_validates_data_but_never_publishes_a_model(provider, tmp_path, capsys):
    dataset = tmp_path / "training.jsonl"
    dataset.write_text('{"feature_x": 1, "primary_label": 1, "mae_premium": 2}\n', encoding="utf-8")
    output = tmp_path / "model.txt"
    for task in ("binary", "mae"):
        args = ["--task", task, "--input", str(dataset)]
        assert main([*args, "--dry-run"]) == 0
        assert main([*args, "--output", str(output)]) == 3
        assert "temporarily disabled" in capsys.readouterr().err
    assert not output.exists() and not provider.mock_calls


def test_standard_requirements_exclude_lightgbm():
    requirements = Path(__file__).resolve().parents[3] / "requirements.txt"
    lines = requirements.read_text(encoding="utf-8").lower().splitlines()
    assert not any(line.strip().startswith("lightgbm") for line in lines)

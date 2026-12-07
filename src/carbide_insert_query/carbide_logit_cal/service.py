"""Max-shifted LogSumExp/Softmax calibration, ECE fitting, and Helmholtz OOD rejection."""

from __future__ import annotations

import decimal
import math
from typing import Sequence

from carbide_insert_query.carbide_logit_cal.contracts import (
    CalibrationConfig,
    CalibrationError,
    CalibrationResult,
    EceReport,
)


class CarbideLogitCalService:
    """Numerically stable logit calibrator with Helmholtz free-energy OOD guard."""

    def __init__(self, config: CalibrationConfig | None = None) -> None:
        self.config = config or CalibrationConfig()
        if self.config.temperature <= 0.0:
            raise CalibrationError("Temperature must be strictly positive")

    @staticmethod
    def _validate_logits(logits: Sequence[float]) -> list[float]:
        if not logits:
            raise CalibrationError("Logits sequence must not be empty")
        vals = [float(x) for x in logits]
        if any(math.isnan(x) or math.isinf(x) for x in vals):
            raise CalibrationError("Logits contain non-finite NaN or Inf values")
        return vals

    def stable_logsumexp(self, logits: Sequence[float]) -> float:
        """Compute log(sum(exp(x_i))) using local max-shift to prevent ±500 overflow/underflow."""
        vals = self._validate_logits(logits)
        max_val = max(vals)
        shifted_sum = sum(math.exp(x - max_val) for x in vals)
        return max_val + math.log(shifted_sum)

    def decimal_reference_logsumexp(self, logits: Sequence[float], prec: int = 60) -> float:
        """Compute high-precision Decimal LogSumExp reference oracle for parity auditing."""
        vals = self._validate_logits(logits)
        with decimal.localcontext() as ctx:
            ctx.prec = prec
            max_val = decimal.Decimal(str(max(vals)))
            total = sum((decimal.Decimal(str(x)) - max_val).exp() for x in vals)
            return float(max_val + total.ln())

    def stable_softmax(self, logits: Sequence[float], temperature: float = 1.0) -> list[float]:
        """Compute temperature-scaled Softmax probabilities safely without overflow or 0/0."""
        if temperature <= 0.0 or math.isnan(temperature) or math.isinf(temperature):
            raise CalibrationError(f"Invalid temperature: {temperature}")
        vals = self._validate_logits(logits)
        scaled = [x / temperature for x in vals]
        max_scaled = max(scaled)
        exps = [math.exp(z - max_scaled) for z in scaled]
        denom = sum(exps)
        return [e / denom for e in exps]

    def helmholtz_free_energy(self, logits: Sequence[float], temperature: float | None = None) -> float:
        """Compute Helmholtz free energy F(x; T) = -T * LogSumExp(z / T)."""
        temp = self.config.temperature if temperature is None else float(temperature)
        if temp <= 0.0:
            raise CalibrationError(f"Temperature must be positive, got {temp}")
        vals = self._validate_logits(logits)
        scaled = [x / temp for x in vals]
        return -temp * self.stable_logsumexp(scaled)

    def calibrate_candidates(
        self,
        candidate_logits: dict[str, float],
        temperature: float | None = None,
    ) -> CalibrationResult:
        """Calibrate candidate logits, compute free energy, and flag OOD queries."""
        if not candidate_logits:
            raise CalibrationError("candidate_logits mapping must not be empty")
        temp = self.config.temperature if temperature is None else float(temperature)
        names = list(candidate_logits.keys())
        raw_vals = [float(candidate_logits[k]) for k in names]

        lse = self.stable_logsumexp(raw_vals)
        probs = self.stable_softmax(raw_vals, temperature=temp)
        free_energy = self.helmholtz_free_energy(raw_vals, temperature=temp)

        prob_map = {name: prob for name, prob in zip(names, probs)}
        ranked = tuple(sorted(prob_map.items(), key=lambda kv: (-kv[1], kv[0])))
        top_candidate, top_prob = ranked[0]

        ood_reasons: list[str] = []
        if free_energy > self.config.free_energy_threshold:
            ood_reasons.append("OOD_HIGH_FREE_ENERGY")
        if top_prob < self.config.min_top_probability:
            ood_reasons.append("LOW_CALIBRATED_CONFIDENCE")

        return CalibrationResult(
            probabilities=prob_map,
            ranked_candidates=ranked,
            top_candidate=top_candidate,
            top_probability=top_prob,
            log_sum_exp=lse,
            free_energy=free_energy,
            temperature=temp,
            is_ood=bool(ood_reasons),
            ood_reasons=tuple(ood_reasons),
        )

    def compute_ece(
        self,
        logit_rows: Sequence[Sequence[float]],
        labels: Sequence[int],
        temperature: float = 1.0,
    ) -> tuple[float, float]:
        """Compute Expected Calibration Error (ECE) and mean Negative Log-Likelihood (NLL)."""
        if len(logit_rows) != len(labels) or not logit_rows:
            raise CalibrationError("logit_rows and labels must have identical non-zero length")

        num_bins = max(2, self.config.num_ece_bins)
        bin_counts = [0] * num_bins
        bin_conf_sum = [0.0] * num_bins
        bin_acc_sum = [0.0] * num_bins
        nll_total = 0.0

        for logits, label in zip(logit_rows, labels):
            probs = self.stable_softmax(logits, temperature=temperature)
            if not (0 <= label < len(probs)):
                raise CalibrationError(f"Label {label} out of range for {len(probs)} classes")
            pred_idx = max(range(len(probs)), key=lambda i: probs[i])
            conf = probs[pred_idx]
            acc = 1.0 if pred_idx == label else 0.0
            nll_total += -math.log(max(probs[label], 1e-15))

            bin_idx = min(num_bins - 1, int(conf * num_bins))
            bin_counts[bin_idx] += 1
            bin_conf_sum[bin_idx] += conf
            bin_acc_sum[bin_idx] += acc

        total = float(len(logit_rows))
        ece = 0.0
        for idx in range(num_bins):
            if bin_counts[idx] == 0:
                continue
            avg_conf = bin_conf_sum[idx] / bin_counts[idx]
            avg_acc = bin_acc_sum[idx] / bin_counts[idx]
            ece += (bin_counts[idx] / total) * abs(avg_acc - avg_conf)

        return ece, nll_total / total

    def fit_temperature(
        self,
        logit_rows: Sequence[Sequence[float]],
        labels: Sequence[int],
        t_min: float = 0.25,
        t_max: float = 5.0,
    ) -> EceReport:
        """Find temperature T minimizing validation NLL via coarse-to-fine grid search."""
        uncal_ece, uncal_nll = self.compute_ece(logit_rows, labels, temperature=1.0)
        best_t = 1.0
        best_nll = uncal_nll

        steps = 48
        for idx in range(steps + 1):
            t = t_min + (t_max - t_min) * (idx / steps)
            _, nll = self.compute_ece(logit_rows, labels, temperature=t)
            if nll < best_nll:
                best_nll = nll
                best_t = t

        # Local refinement around best coarse temperature
        low = max(0.05, best_t - 0.15)
        high = best_t + 0.15
        for idx in range(31):
            t = low + (high - low) * (idx / 30.0)
            _, nll = self.compute_ece(logit_rows, labels, temperature=t)
            if nll < best_nll:
                best_nll = nll
                best_t = t

        cal_ece, cal_nll = self.compute_ece(logit_rows, labels, temperature=best_t)
        return EceReport(
            uncalibrated_ece=uncal_ece,
            calibrated_ece=cal_ece,
            uncalibrated_nll=uncal_nll,
            calibrated_nll=cal_nll,
            fitted_temperature=best_t,
            sample_count=len(logit_rows),
        )

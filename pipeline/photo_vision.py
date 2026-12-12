#!/usr/bin/env python3
"""Real Hotel Photo Pixel Inspector & Local Zero-Shot OpenCLIP Vision Classifier.

Strictly zero AI image generation. Used purely to:
  1. Detect blank/solid/low-entropy/transparent-logo/broken images mathematically.
  2. Detect human portraits/people, logos/banners/menus/QR, maps, and clipart/irrelevant
     graphics using local CPU OpenCLIP (MobileCLIP-S2 with SigLIP/ViT-B-32 fallback).
  3. Rank verified real hotel photographs (exterior/pool > room > lobby/dining > food)
     so the best authentic hotel image becomes the cover photo.
"""
from __future__ import annotations

import hashlib
import io
import math
from typing import Any

import numpy as np
from PIL import Image, ImageOps

PROMPT_GROUPS: dict[str, list[str]] = {
    "GOOD_EXTERIOR": [
        "an exterior photograph of a hotel building, resort facade, or inn architecture",
        "an outdoor photograph of a hotel swimming pool, resort garden, terrace, or balcony view",
        "an aerial landscape photograph, coastal scenery, resort grounds, or scenic outdoor view at a hotel",
    ],
    "GOOD_ROOM": [
        "an interior photograph of a hotel bedroom or suite with a bed",
        "an interior photograph of a modern hotel bathroom or guest room living space",
    ],
    "GOOD_INTERIOR": [
        "an interior photograph of a hotel lobby, reception lounge, bar, or hotel restaurant dining room",
    ],
    "GOOD_FOOD": [
        "a photograph of a hotel breakfast buffet, dining table, or plated restaurant meal",
    ],
    "BAD_PERSON": [
        "a portrait photograph or headshot of a person, chef, hotel staff member, or smiling human face",
        "a close-up photograph of people, a couple, or a group posing for the camera",
        "a fashion model, wedding portrait, or person posing outdoors",
    ],
    "BAD_LOGO_TEXT": [
        "a company logo, brand wordmark, graphic emblem, icon, or badge on a plain background",
        "a promotional poster, flyer, discount banner, menu document, certificate, or QR code with text",
    ],
    "BAD_BLANK_ABSTRACT": [
        "a solid color background, blank white screen, blank black screen, or plain paper texture",
    ],
    "BAD_MAP_DIAGRAM": [
        "a geographical map, street map, floor plan, diagram, chart, or website screenshot",
    ],
    "BAD_IRRELEVANT": [
        "a cartoon illustration, clipart drawing, stock luggage graphic, casino slot machine, or error graphic",
    ],
}

GOOD_GROUPS = ("GOOD_EXTERIOR", "GOOD_ROOM", "GOOD_INTERIOR", "GOOD_FOOD")
BAD_GROUPS = ("BAD_PERSON", "BAD_LOGO_TEXT", "BAD_BLANK_ABSTRACT", "BAD_MAP_DIAGRAM", "BAD_IRRELEVANT")
HARD_PIXEL_REJECTS = frozenset({
    "decode_err",
    "pixel_tiny",
    "pixel_solid_or_blank",
    "pixel_low_entropy",
    "pixel_flat_background",
    "pixel_transparent_logo",
})

# Default decision thresholds (tuned via local 35-image calibration test)
DEFAULT_THRESHOLDS = {
    "clear_reject_bad_prob": 0.85,
    "clear_reject_pair_bad_prob": 0.68,
    "clear_reject_top_bad_prob": 0.54,
    "borderline_bad_prob": 0.28,
    "keep_good_prob": 0.72,
    "new_photo_min_good": 0.65,
    "new_photo_max_bad": 0.22,
    "new_photo_max_person": 0.18,
    "new_photo_max_logo": 0.18,
}


def compute_dhash64(im: Image.Image) -> str:
    """Compute 64-bit grayscale horizontal difference hash as 16-char hex."""
    g = im.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = np.asarray(g, dtype=np.uint8)
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | int(px[y, x] > px[y, x + 1])
    return f"{bits:016x}"


def hamming_dhash(h1: str, h2: str) -> int:
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except Exception:
        return 64


def inspect_pixels(img_bytes: bytes) -> dict[str, Any]:
    """Full image decode + mathematical pixel health check (zero AI)."""
    sha = hashlib.sha256(img_bytes).hexdigest() if img_bytes else ""
    out: dict[str, Any] = {
        "pixel_ok": False,
        "hard_bad": False,
        "reject_reason": "",
        "width": 0,
        "height": 0,
        "aspect": 0.0,
        "format": "",
        "sha256": sha,
        "dhash": "",
        "rgb_std": 0.0,
        "gray_entropy": 0.0,
        "dominant_ratio": 0.0,
        "edge_density": 0.0,
        "alpha_ratio": 0.0,
        "border_std": 0.0,
        "logo_border_suspect": False,
    }
    if not img_bytes:
        out["hard_bad"] = True
        out["reject_reason"] = "decode_err"
        return out

    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_im:
            raw_im.load()
            fmt = (raw_im.format or "").upper()
            im = ImageOps.exif_transpose(raw_im)
            w, h = im.size
            out["width"] = int(w)
            out["height"] = int(h)
            out["format"] = fmt
            aspect = round(w / max(1, h), 3)
            out["aspect"] = aspect

            # Transparency check before RGB flatten
            has_alpha = im.mode in ("RGBA", "LA", "PA") or (
                im.mode == "P" and "transparency" in im.info
            )
            if has_alpha:
                rgba_small = im.convert("RGBA").resize((128, 128), Image.Resampling.BILINEAR)
                alpha = np.asarray(rgba_small, dtype=np.uint8)[:, :, 3]
                alpha_ratio = float(np.mean(alpha < 200))
                out["alpha_ratio"] = round(alpha_ratio, 4)
                if alpha_ratio > 0.25:
                    out["hard_bad"] = True
                    out["reject_reason"] = "pixel_transparent_logo"
                    out["dhash"] = compute_dhash64(im)
                    return out

            rgb_small = im.convert("RGB").resize((128, 128), Image.Resampling.BILINEAR)
            out["dhash"] = compute_dhash64(rgb_small)

            arr = np.asarray(rgb_small, dtype=np.float32)
            rgb_std = float(np.std(arr))
            out["rgb_std"] = round(rgb_std, 2)

            gray_im = rgb_small.convert("L")
            gray = np.asarray(gray_im, dtype=np.uint8)
            hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
            p = hist[hist > 0] / float(gray.size)
            gray_entropy = float(-np.sum(p * np.log2(p)))
            out["gray_entropy"] = round(gray_entropy, 3)

            # Top-2 quantized 4-bit-per-channel color dominance + edge density
            q = np.asarray(rgb_small, dtype=np.uint16) >> 4
            bins = ((q[:, :, 0] << 8) | (q[:, :, 1] << 4) | q[:, :, 2]).ravel()
            counts = np.bincount(bins, minlength=4096)
            top2 = int(np.sort(counts)[-2:].sum())
            dominant_ratio = top2 / float(bins.size)
            out["dominant_ratio"] = round(dominant_ratio, 4)

            gf = gray.astype(np.float32)
            gx = np.abs(gf[:, 1:] - gf[:, :-1])
            gy = np.abs(gf[1:, :] - gf[:-1, :])
            edge_density = 0.5 * (float(np.mean(gx > 18.0)) + float(np.mean(gy > 18.0)))
            out["edge_density"] = round(edge_density, 4)

            # Outer 10% border flatness (common on logos / framed banners)
            mask = np.zeros((128, 128), dtype=bool)
            mask[:13, :] = True
            mask[-13:, :] = True
            mask[:, :13] = True
            mask[:, -13:] = True
            border_std = float(np.std(arr[mask]))
            out["border_std"] = round(border_std, 2)
            out["logo_border_suspect"] = bool(border_std < 6.0 and gray_entropy < 4.5)

            if fmt in ("SVG", "GIF", "ICO"):
                out["hard_bad"] = True
                out["reject_reason"] = f"bad_format_{fmt.lower()}"
                return out
            if w < 240 or h < 150:
                out["hard_bad"] = True
                out["reject_reason"] = "pixel_tiny"
                return out
            if rgb_std < 14.0:
                out["hard_bad"] = True
                out["reject_reason"] = "pixel_solid_or_blank"
                return out
            if gray_entropy < 3.4:
                out["hard_bad"] = True
                out["reject_reason"] = "pixel_low_entropy"
                return out
            if dominant_ratio > 0.78 and edge_density < 0.03:
                out["hard_bad"] = True
                out["reject_reason"] = "pixel_flat_background"
                return out

            if w < 480 or h < 300:
                out["reject_reason"] = "pixel_below_min_dims"
                return out
            if not (0.55 <= aspect <= 2.65):
                out["reject_reason"] = "pixel_extreme_aspect"
                return out

            out["pixel_ok"] = True
            return out
    except Exception:
        out["hard_bad"] = True
        out["reject_reason"] = "decode_err"
        return out


class VisionClassifier:
    """CPU OpenCLIP zero-shot classifier for real hotel photo verification & ranking."""

    MODEL_CANDIDATES = (
        ("MobileCLIP2-S0", "dfndr2b"),
        ("MobileCLIP-S2", "datacompdr"),
        ("ViT-B-16-SigLIP", "webli"),
        ("ViT-B-32", "laion2b_s34b_b79k"),
    )

    def __init__(
        self,
        model_name: str | None = None,
        pretrained: str | None = None,
        num_threads: int = 4,
        thresholds: dict[str, float] | None = None,
    ) -> None:
        import open_clip
        import torch

        torch.set_num_threads(max(1, int(num_threads)))
        self._torch = torch
        self.thresholds = dict(DEFAULT_THRESHOLDS)
        if thresholds:
            self.thresholds.update(thresholds)

        candidates = (
            [(model_name, pretrained)]
            if model_name and pretrained
            else list(self.MODEL_CANDIDATES)
        )
        last_err: Exception | None = None
        for mn, pt in candidates:
            try:
                model, _, preprocess = open_clip.create_model_and_transforms(
                    mn, pretrained=pt, device="cpu"
                )
                model.eval()
                try:
                    from timm.utils.model import reparameterize_model

                    model = reparameterize_model(model)
                except Exception:
                    pass
                tokenizer = open_clip.get_tokenizer(mn)
                self.model_name = mn
                self.pretrained = pt
                self.model = model
                self.preprocess = preprocess
                self.tokenizer = tokenizer
                break
            except Exception as ex:
                last_err = ex
        else:
            raise RuntimeError(f"Could not initialize any OpenCLIP model: {last_err}")

        # Precompute normalized text embeddings per prompt + group slices
        self.group_names = list(PROMPT_GROUPS.keys())
        self._group_slices: list[tuple[str, int, int]] = []
        flat_prompts: list[str] = []
        for gname in self.group_names:
            start = len(flat_prompts)
            plist = PROMPT_GROUPS[gname]
            flat_prompts.extend(plist)
            self._group_slices.append((gname, start, len(flat_prompts)))

        with torch.inference_mode():
            toks = self.tokenizer(flat_prompts)
            tf = self.model.encode_text(toks)
            tf = tf / tf.norm(dim=-1, keepdim=True)
            self._text_features = tf
            ls = getattr(self.model, "logit_scale", None)
            if ls is not None:
                scale = float(ls.exp().clamp(max=100.0).item())
            else:
                scale = 20.0
            self.scale = min(scale, 35.0)

    def classify_batch(
        self,
        pil_images: list[Image.Image],
        dims: list[tuple[int, int]] | None = None,
    ) -> list[dict[str, Any]]:
        """Classify a batch of PIL images on CPU, returning scores, hero_score, and verdict."""
        if not pil_images:
            return []
        torch = self._torch
        tensors = [self.preprocess(im.convert("RGB")) for im in pil_images]
        batch = torch.stack(tensors, dim=0)

        with torch.inference_mode():
            imf = self.model.encode_image(batch)
            imf = imf / imf.norm(dim=-1, keepdim=True)
            sim = (imf @ self._text_features.T) * self.scale  # [B, N_prompts]

            group_logits = []
            for _, s, e in self._group_slices:
                g_sim = sim[:, s:e]
                group_logits.append(g_sim.max(dim=1).values)
            gmat = torch.stack(group_logits, dim=1)  # [B, N_groups]
            probs = torch.softmax(gmat, dim=1).cpu().numpy()
            raw_sims = (sim / self.scale).cpu().numpy()

        results: list[dict[str, Any]] = []
        th = self.thresholds
        for idx in range(len(pil_images)):
            row_p = probs[idx]
            scores = {g: round(float(row_p[gi]), 4) for gi, g in enumerate(self.group_names)}
            p_good = round(sum(scores[g] for g in GOOD_GROUPS), 4)
            p_bad = round(sum(scores[g] for g in BAD_GROUPS), 4)
            top_group = max(self.group_names, key=lambda g: scores[g])
            top_bad_group = max(BAD_GROUPS, key=lambda g: scores[g])
            top_bad_prob = scores[top_bad_group]

            w, h = dims[idx] if dims and idx < len(dims) else pil_images[idx].size
            aspect = w / max(1, h)
            landscape_bonus = 0.08 if 1.2 <= aspect <= 2.1 else (0.03 if 0.9 <= aspect < 1.2 else 0.0)
            hero_score = (
                1.35 * scores["GOOD_EXTERIOR"]
                + 1.15 * scores["GOOD_ROOM"]
                + 0.95 * scores["GOOD_INTERIOR"]
                + 0.40 * scores["GOOD_FOOD"]
                - 2.00 * p_bad
                + landscape_bonus
            )

            if p_bad >= th["clear_reject_bad_prob"] or (
                p_bad >= th["clear_reject_pair_bad_prob"] and top_bad_prob >= th["clear_reject_top_bad_prob"]
            ):
                verdict = "reject"
            elif p_bad >= th["borderline_bad_prob"] or top_group in BAD_GROUPS:
                verdict = "borderline"
            elif p_good >= th["keep_good_prob"] and top_group in GOOD_GROUPS:
                verdict = "keep"
            else:
                verdict = "borderline"

            results.append({
                "model": f"{self.model_name}/{self.pretrained}",
                "scores": scores,
                "p_good": p_good,
                "p_bad": p_bad,
                "p_person": scores["BAD_PERSON"],
                "p_logo": scores["BAD_LOGO_TEXT"],
                "top_group": top_group,
                "top_bad_group": top_bad_group,
                "hero_score": round(hero_score, 4),
                "verdict": verdict,
                "max_cos_good": round(float(raw_sims[idx, : sum(len(PROMPT_GROUPS[g]) for g in GOOD_GROUPS)].max()), 4),
                "max_cos_bad": round(float(raw_sims[idx, sum(len(PROMPT_GROUPS[g]) for g in GOOD_GROUPS) :].max()), 4),
            })
        return results

import glob
import os
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
ORIG_HLSL = os.path.join(BASE, "hdr_shaders", "7c649c422f6208e4.pixel.hlsl")
ORIG_7C64_DXIL = sys.argv[sys.argv.index("--orig-dxil") + 1] if "--orig-dxil" in sys.argv else os.path.join(BASE, "..", "bin", "shader-replace", "7c649c422f6208e4.pixel.dxil")
ORIG_6C94_DXIL = sys.argv[sys.argv.index("--orig-6c94") + 1] if "--orig-6c94" in sys.argv else os.path.join(BASE, "hdr_shaders", "6c948c6e56430fb7_t0.cso")
OUT_HDR = os.path.join(BASE, "renodx_ps_dxil.h")


def find_dxc() -> str:
    env_dxc = os.environ.get("DXC")
    if env_dxc and os.path.isfile(env_dxc):
        return env_dxc
    path_dxc = shutil.which("dxc.exe") or shutil.which("dxc")
    if path_dxc:
        return path_dxc
    kits = sorted(
        glob.glob(r"C:\Program Files (x86)\Windows Kits\10\bin\*\x64\dxc.exe"),
        reverse=True,
    )
    if kits:
        return kits[0]
    raise FileNotFoundError("Could not locate dxc.exe. Install the Windows 10/11 SDK or set the DXC environment variable.")


DXC = find_dxc()


def fnv1a64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


with open(ORIG_HLSL, "r", encoding="utf-8") as f:
    base_src = f.read()

RENODX_CBUFFER_AND_FUNCS = r"""
// ============================================================================
// RenoDX Pre-UI Linear AP1 HDR Tonemapper & Color Grading (register b13, space50)
// ============================================================================
cbuffer RenoDXConfig : register(b13, space50)
{
    float rdx_tone_map_type;        // 0=Vanilla, 1=RenoDRT, 2=ACES, 3=DICE, 4=Reinhard
    float rdx_peak_nits;            // Target display peak brightness (nits)
    float rdx_game_nits;            // Game paper white brightness (nits, ref 203)
    uint  rdx_heap_view_slot;       // Host larp heap_view_slot (e.g. 606783; auto-detected from DXIL)
    float rdx_exposure;             // Linear exposure multiplier (1.0 = neutral)
    float rdx_highlights;           // Highlight gain/power (1.0 = neutral)
    float rdx_shadows;              // Shadow lift/depth (1.0 = neutral)
    float rdx_contrast;             // Contrast around 18% mid-gray (1.0 = neutral)
    float rdx_saturation;           // Global saturation (1.0 = neutral)
    float rdx_highlight_saturation; // Highlight chroma boost/rolloff (1.0 = neutral)
    float rdx_blowout;              // Highlight desaturation / blowout (0.0..1.0)
    float rdx_flare;                // Smooth black-floor / flare fix (0.0..1.0)
    float rdx_hue_correction;       // Hue preservation toward reference (0.0..1.0)
    float rdx_color_grade_strength; // 3D LUT color grade strength (0.0..1.0)
    float rdx_vignette_strength;    // HDR vignette strength (0.0=removed, 1.0=vanilla)
    float rdx_flags;                // > 0.5 = active
};

static const float3 RDX_AP1_LUMA = float3(0.272228718f, 0.674081683f, 0.0536895208f);

// Safe raw-buffer byte offset matching larp-shader's unsigned wrap guard + 2^31-64 clamp
uint rdx_safe_raw_off(uint base_off, uint field_off)
{
    uint sum = base_off + field_off;
    return min((sum < base_off) ? field_off : sum, 2147483584u);
}

// Legacy multiply (0 * Inf = 0, matching console v_mul_legacy_f32 for reverse-Z sky depth = +Inf)
float rdx_mul_legacy(float a, float b)
{
    return (a == 0.0f || b == 0.0f) ? 0.0f : (a * b);
}

float rdx_luma(float3 c)
{
    return dot(c, RDX_AP1_LUMA);
}

// Sanitize NaN -> 0 and +Inf -> 65504 so +Inf / +Inf never produces NaN black pixels (M3)
float3 rdx_sanitize(float3 c)
{
    c.x = isnan(c.x) ? 0.0f : clamp(c.x, 0.0f, 65504.0f);
    c.y = isnan(c.y) ? 0.0f : clamp(c.y, 0.0f, 65504.0f);
    c.z = isnan(c.z) ? 0.0f : clamp(c.z, 0.0f, 65504.0f);
    return c;
}

// Luma- & hue-preserving saturation that never pushes channels negative (M4)
float3 rdx_apply_saturation(float3 c, float y, float sat)
{
    if (sat <= 1.0f)
    {
        return max(lerp(float3(y, y, y), c, max(sat, 0.0f)), 0.0f);
    }
    float min_c = min(c.r, min(c.g, c.b));
    float max_sat = (y > min_c + 1e-6f) ? (y / (y - min_c)) : sat;
    float eff_sat = min(sat, max_sat);
    return max(lerp(float3(y, y, y), c, eff_sat), 0.0f);
}

// Combine per-channel and luminance-preserving curves without EVER exceeding peak on saturated primaries (C4)
// and apply optional highlight blowout uniformly across all tone mappers (M2)
float3 rdx_finish_tonemap(float3 by_chan, float3 by_luma, float y_tm, float peak, float blowout, float hue_corr)
{
    // Clamp by_luma along constant-luminance axis toward neutral y_tm so max(r,g,b) <= peak
    float max_l = max(by_luma.r, max(by_luma.g, by_luma.b));
    float3 by_luma_safe = by_luma;
    if (max_l > peak && max_l > y_tm + 1e-6f)
    {
        float t = saturate((peak - y_tm) / (max_l - y_tm));
        by_luma_safe = lerp(float3(y_tm, y_tm, y_tm), by_luma, t);
    }
    by_luma_safe = clamp(by_luma_safe, 0.0f, peak);
    by_chan = clamp(by_chan, 0.0f, peak);

    // Blend between natural per-channel rolloff and luminance/hue-preserving rolloff (guaranteed <= peak)
    float3 res = lerp(by_chan, by_luma_safe, saturate(hue_corr));

    // Optional highlight blowout (desaturate very bright highlights toward white)
    if (blowout > 0.001f && y_tm > 0.18f)
    {
        float y_res = max(rdx_luma(res), 0.0f);
        float t = saturate((y_res - 0.18f) / max(peak - 0.18f, 0.1f));
        res = lerp(res, float3(y_res, y_res, y_res), saturate(blowout * t * t));
    }
    return clamp(res, 0.0f, peak);
}

// Smooth high-headroom RenoDRT rational highlight rolloff:
// 1:1 linear through mid-gray (0.18), paper white (1.0), and bright diffuse highlights up to 65% of peak
// (e.g. 520 nits on an 800-nit display), then C1-smooth rational shoulder reaching true peak cleanly.
float rdx_renodrt_scalar(float x, float peak, float white_clip)
{
    x = max(x, 0.0f);
    float shoulder = peak * 0.65f;
    if (x <= shoulder) return x;
    float d = max(peak - shoulder, 1e-4f);
    float wc = max(white_clip, peak * 2.5f);
    float u = (x - shoulder) / d;
    float w = max((wc - shoulder) / d, 1.5f);
    float y = (u * (1.0f + u / (w * w))) / (1.0f + u);
    return shoulder + d * min(y, 1.0f);
}

float3 rdx_tonemap_renodrt(float3 c, float peak, float blowout, float hue_corr)
{
    float y = max(rdx_luma(c), 0.0f);
    float y_tm = rdx_renodrt_scalar(y, peak, 10.0f);
    float3 by_luma = (y > 1e-6f) ? (c * (y_tm / y)) : float3(0.0f, 0.0f, 0.0f);
    float3 by_chan = float3(
        rdx_renodrt_scalar(c.r, peak, 10.0f),
        rdx_renodrt_scalar(c.g, peak, 10.0f),
        rdx_renodrt_scalar(c.b, peak, 10.0f)
    );
    return rdx_finish_tonemap(by_chan, by_luma, y_tm, peak, blowout, hue_corr);
}

// High-headroom ACES-inspired filmic curve: rich shadow toe (1.10), exact f(0.18)=0.18,
// crisp midtone punch, and smooth shoulder scaling cleanly to true peak across 200-4000 nits.
float rdx_aces_scalar(float x, float peak)
{
    x = max(x, 0.0f);
    const float toe = 1.10f;
    if (x <= 0.18f)
    {
        return 0.18f * pow(max(x / 0.18f, 0.0f), toe);
    }
    float xs = 0.18f + (x - 0.18f) * toe;
    float sh = peak * 0.45f;
    if (xs <= sh) return xs;
    float d = max(peak - sh, 1e-4f);
    float wc = max(12.0f, peak * 3.0f);
    float u = (xs - sh) / d;
    float w = max((wc - sh) / d, 1.5f);
    float y = (u * (1.0f + u / (w * w))) / (1.0f + u);
    return sh + d * min(y, 1.0f);
}

float3 rdx_tonemap_aces(float3 c, float peak, float blowout, float hue_corr)
{
    float y = max(rdx_luma(c), 0.0f);
    float y_tm = rdx_aces_scalar(y, peak);
    float3 by_luma = (y > 1e-6f) ? (c * (y_tm / y)) : float3(0.0f, 0.0f, 0.0f);
    float3 by_chan = float3(
        rdx_aces_scalar(c.r, peak),
        rdx_aces_scalar(c.g, peak),
        rdx_aces_scalar(c.b, peak)
    );
    return rdx_finish_tonemap(by_chan, by_luma, y_tm, peak, blowout, hue_corr);
}

// True Frostbite/RenoDX DICE HDR shoulder: 1:1 linear up to 50% of peak (400 nits on 800-nit display),
// smooth C1 exponential rolloff to peak.
float rdx_dice_scalar(float x, float peak)
{
    x = max(x, 0.0f);
    float start = peak * 0.50f;
    if (x <= start) return x;
    float d = max(peak - start, 1e-4f);
    return start + d * (1.0f - exp(-(x - start) / d));
}

float3 rdx_tonemap_dice(float3 c, float peak, float blowout, float hue_corr)
{
    float y = max(rdx_luma(c), 0.0f);
    float y_tm = rdx_dice_scalar(y, peak);
    float3 by_luma = (y > 1e-6f) ? (c * (y_tm / y)) : float3(0.0f, 0.0f, 0.0f);
    float3 by_chan = float3(
        rdx_dice_scalar(c.r, peak),
        rdx_dice_scalar(c.g, peak),
        rdx_dice_scalar(c.b, peak)
    );
    return rdx_finish_tonemap(by_chan, by_luma, y_tm, peak, blowout, hue_corr);
}

// Extended Reinhard: 1:1 linear through mid-gray (0.18) and diffuse white (0.35*peak),
// soft classic Reinhard rolloff scaling cleanly to true peak across 200-4000 nits.
float rdx_reinhard_scalar(float x, float peak)
{
    x = max(x, 0.0f);
    float sh = min(peak * 0.35f, 1.0f);
    if (x <= sh) return x;
    float d = max(peak - sh, 1e-4f);
    float wc = max(10.0f, peak * 2.5f);
    float u = (x - sh) / d;
    float w = max((wc - sh) / d, 1.5f);
    float y = (u * (1.0f + u / (w * w))) / (1.0f + u);
    return sh + d * min(y, 1.0f);
}

float3 rdx_tonemap_reinhard(float3 c, float peak, float blowout, float hue_corr)
{
    float y = max(rdx_luma(c), 0.0f);
    float y_tm = rdx_reinhard_scalar(y, peak);
    float3 by_luma = (y > 1e-6f) ? (c * (y_tm / y)) : float3(0.0f, 0.0f, 0.0f);
    float3 by_chan = float3(
        rdx_reinhard_scalar(c.r, peak),
        rdx_reinhard_scalar(c.g, peak),
        rdx_reinhard_scalar(c.b, peak)
    );
    return rdx_finish_tonemap(by_chan, by_luma, y_tm, peak, blowout, hue_corr);
}

float3 rdx_apply_user_grading(float3 c, float peak)
{
    c = rdx_sanitize(c);
    // 1. Exposure
    c *= max(rdx_exposure, 0.0f);

    float y = rdx_luma(c);
    if (y > 1e-6f)
    {
        float y_new = y;
        // 2. Contrast around 0.18 mid-gray
        if (abs(rdx_contrast - 1.0f) > 0.001f)
        {
            y_new = pow(max(y_new / 0.18f, 1e-6f), max(rdx_contrast, 0.05f)) * 0.18f;
        }
        // 3. Highlights (strictly monotonic above 0.18 — fixes H2 solarization)
        if (abs(rdx_highlights - 1.0f) > 0.001f && y_new > 0.18f)
        {
            y_new = pow(y_new / 0.18f, max(rdx_highlights, 0.05f)) * 0.18f;
        }
        // 4. Shadows (log-symmetric power below 0.18 — fixes L1)
        if (abs(rdx_shadows - 1.0f) > 0.001f && y_new < 0.18f)
        {
            float s = saturate(y_new / 0.18f);
            float exp_s = exp2(1.0f - clamp(rdx_shadows, 0.0f, 2.0f));
            y_new = pow(s, exp_s) * 0.18f;
        }
        // 5. Flare / Black-floor fix (gentle smooth toe to true 0.0 — L1)
        if (rdx_flare > 0.001f)
        {
            float k = rdx_flare * 0.005f;
            y_new = y_new * (y_new / (y_new + k));
        }
        c *= (y_new / y);
    }

    // 6. Saturation & Highlight Saturation (luma- & hue-safe — fixes M4)
    float y2 = rdx_luma(c);
    if (abs(rdx_saturation - 1.0f) > 0.001f)
    {
        c = rdx_apply_saturation(c, y2, rdx_saturation);
    }
    if (abs(rdx_highlight_saturation - 1.0f) > 0.001f && y2 > 0.18f)
    {
        float hw = smoothstep(0.18f, max(peak, 1.0f), y2);
        float hs = lerp(1.0f, rdx_highlight_saturation, hw);
        c = rdx_apply_saturation(c, y2, hs);
    }
    return rdx_sanitize(c);
}
"""


def build_composite_variant(has_dm: bool, has_nmb: bool, has_mlut: bool) -> str:
    src = base_src

    # 1. Insert cbuffer + functions right after UserData cbuffer
    anchor1 = "cbuffer UserData : register(b0, space0) { uint4 ud[3]; };   // ud[2].x table A (dword 8), .y table B (dword 9)"
    assert anchor1 in src, "anchor1 not found"
    src = src.replace(anchor1, anchor1 + "\n" + RENODX_CBUFFER_AND_FUNCS, 1)

    # 2. Hoist dynamic heap_view_slot (default 606783u) right at top of frag_main()
    anchor_hv = "    uint4 _498 = ud[2];"
    assert anchor_hv in src, "anchor_hv not found"
    src = src.replace(
        anchor_hv,
        anchor_hv + "\n    uint rdx_hv_slot = (rdx_heap_view_slot > 0u) ? rdx_heap_view_slot : 606783u;",
        1,
    )
    # Replace hardcoded 606783u in base constant views (B+1344, B+1280, B+1312) with dynamic rdx_hv_slot
    for old_slot, new_slot in [
        ("uint cb_slot = min((cb_hi ? 606783u : cb_word), 999999u);",
         "uint cb_slot = cb_hi ? rdx_hv_slot : min(cb_word, 999999u);"),
        ("uint _4018 = min((_4014 ? 606783u : _4012), 999999u);",
         "uint _4018 = _4014 ? rdx_hv_slot : min(_4012, 999999u);"),
        ("uint _2659 = min((_2655 ? 606783u : _2653), 999999u);",
         "uint _2659 = _2655 ? rdx_hv_slot : min(_2653, 999999u);"),
    ]:
        assert old_slot in src, f"slot anchor not found: {old_slot}"
        src = src.replace(old_slot, new_slot, 1)

    # 2b. Hoist rdx_is_hdr once right after _4018 is computed (L2) and optionally compute DM distorted UV (B+960)
    anchor_hdr = "    uint _4018 = _4014 ? rdx_hv_slot : min(_4012, 999999u);"
    assert anchor_hdr in src, "anchor_hdr not found"
    hoist_code = anchor_hdr + "\n    bool rdx_is_hdr = (asuint(asfloat(heap_bab(_4018).Load4(min(_4016, 2147483584u))).w) != 0u);"
    if has_dm:
        hoist_code += "\n    float2 rdx_dm_uv = heap_tex2d(min(_9.Load(((_499 + 960u) >> 5u) << 2u), 999999u)).Sample(_12, float2(TEXCOORD.x, TEXCOORD.y)).xy;"
    src = src.replace(anchor_hdr, hoist_code, 1)

    # 3. For DM variants (+960): use rdx_dm_uv for the distorted scene/depth/bloom/lens samples
    # Verified line-for-line against v1_960.ll (original L210..L520 and L1014 use dist_uv; L697, L700, L739, L1122, L1295 keep raw TEXCOORD.xy)
    if has_dm:
        dm_replacements = [
            ("precise float _29 = TEXCOORD.y - _685.w;",
             "precise float _29 = rdx_dm_uv.y - _685.w;"),
            ("SampleLevel(_12, float2(TEXCOORD.x, TEXCOORD.y), 0.0f).x;",
             "SampleLevel(_12, rdx_dm_uv, 0.0f).x;"),
            ("float4 _760 = heap_tex2d(min(_9.Load(((_499 + 1216u) >> 5u) << 2u), 999999u)).Sample(_13, float2(TEXCOORD.x, TEXCOORD.y));",
             "float4 _760 = heap_tex2d(min(_9.Load(((_499 + 1216u) >> 5u) << 2u), 999999u)).Sample(_13, rdx_dm_uv);"),
            ("precise float _35 = _727 * TEXCOORD.y;",
             "precise float _35 = _727 * rdx_dm_uv.y;"),
            ("precise float _36 = _665.w + saturate(((_727 == 0.0f) || (TEXCOORD.y == 0.0f)) ? 0.0f : _35);",
             "precise float _36 = _665.w + saturate(((_727 == 0.0f) || (rdx_dm_uv.y == 0.0f)) ? 0.0f : _35);"),
            ("precise float _50 = TEXCOORD.x - _878.x;",
             "precise float _50 = rdx_dm_uv.x - _878.x;"),
            ("float _964 = mad(_49, TEXCOORD.y, _959);",
             "float _964 = mad(_49, rdx_dm_uv.y, _959);"),
            ("float _970 = mad(_51, TEXCOORD.y, _957);",
             "float _970 = mad(_51, rdx_dm_uv.y, _957);"),
            ("float _971 = mad(_52, TEXCOORD.y, _958);",
             "float _971 = mad(_52, rdx_dm_uv.y, _958);"),
            ("precise float _55 = _901 * TEXCOORD.x;",
             "precise float _55 = _901 * rdx_dm_uv.x;"),
            ("precise float _56 = _858.x + saturate(((_901 == 0.0f) || (TEXCOORD.x == 0.0f)) ? 0.0f : _55);",
             "precise float _56 = _858.x + saturate(((_901 == 0.0f) || (rdx_dm_uv.x == 0.0f)) ? 0.0f : _55);"),
            ("float _1142 = mad(_69, TEXCOORD.x, _1136);",
             "float _1142 = mad(_69, rdx_dm_uv.x, _1136);"),
            ("float _1143 = mad(_70, TEXCOORD.x, _1138);",
             "float _1143 = mad(_70, rdx_dm_uv.x, _1138);"),
            ("float _1144 = mad(_71, TEXCOORD.x, _1132);",
             "float _1144 = mad(_71, rdx_dm_uv.x, _1132);"),
            ("precise float _78 = TEXCOORD.x - _1228.x;",
             "precise float _78 = rdx_dm_uv.x - _1228.x;"),
            ("precise float _79 = TEXCOORD.y - _1228.y;",
             "precise float _79 = rdx_dm_uv.y - _1228.y;"),
            ("float4 _1359 = heap_tex2d(min(_9.Load(((_499 + 1152u) >> 5u) << 2u), 999999u)).Sample(_13, float2(TEXCOORD.x, TEXCOORD.y));",
             "float4 _1359 = heap_tex2d(min(_9.Load(((_499 + 1152u) >> 5u) << 2u), 999999u)).Sample(_13, rdx_dm_uv);"),
            ("float4 _1532 = heap_tex2d(min(_9.Load(((_499 + 256u) >> 5u) << 2u), 999999u)).Sample(_13, float2(TEXCOORD.x, TEXCOORD.y));",
             "float4 _1532 = heap_tex2d(min(_9.Load(((_499 + 256u) >> 5u) << 2u), 999999u)).Sample(_13, rdx_dm_uv);"),
            ("float4 _3316 = heap_tex2d(min(_9.Load(((_499 + 1120u) >> 5u) << 2u), 999999u)).Sample(_13, float2(TEXCOORD.x, TEXCOORD.y));",
             "float4 _3316 = heap_tex2d(min(_9.Load(((_499 + 1120u) >> 5u) << 2u), 999999u)).Sample(_13, rdx_dm_uv);"),
        ]
        for old, new in dm_replacements:
            assert old in src, f"DM anchor not found: {old}"
            src = src.replace(old, new, 1)

    # 4. For NMB variants (+320): composite the non-motion-blurred foreground layer right after _760
    if has_nmb:
        nmb_uv = "rdx_dm_uv" if has_dm else "float2(TEXCOORD.x, TEXCOORD.y)"
        nmb_samp = "_13" if has_dm else "_14"
        nmb_anchor = f"float4 _760 = heap_tex2d(min(_9.Load(((_499 + 1216u) >> 5u) << 2u), 999999u)).Sample(_13, {nmb_uv});"
        assert nmb_anchor in src, "NMB anchor not found"
        nmb_code = (
            nmb_anchor
            + f"\n    float4 rdx_nmb = heap_tex2d(min(_9.Load(((_499 + 320u) >> 5u) << 2u), 999999u)).SampleLevel({nmb_samp}, {nmb_uv}, 0.0f);"
            + "\n    _760.xyz = mad(1.0f - rdx_nmb.w, _760.xyz, rdx_nmb.xyz);"
        )
        src = src.replace(nmb_anchor, nmb_code, 1)

    # 4b. Fix BYTES_IN_HEAP (bit 31 -> heap_view_slot 606783, byte offset word << 4) on all 3 raw buffer views:
    # larp-gpu only suppresses BYTES_IN_HEAP for its own shader-replace/7c649c42 (Plain); all other 11 translated
    # PS_Composite* variants (NMB, DM, NMBDM, Noise*, MaskedLUTs*) receive bit-31 heap-view descriptors for
    # CPU-fed raw buffers (A+128 exposure, A+192 frame index, B+96 3D LUT blend CB).
    anchor_a128 = """    uint _1377 = _9.Load(((_515 + 128u) >> 5u) << 2u);
    uint _1378 = min(_1377, 999999u);
    float _1392 = asfloat(heap_bab(_1378).Load(_10.Load(min(_1377, 2097151u) << 2u)));   // byte 0 + the view's shift (0x50c)"""
    assert anchor_a128 in src, "anchor_a128 not found"
    src = src.replace(
        anchor_a128,
        """    uint _1377 = _9.Load(((_515 + 128u) >> 5u) << 2u);
    bool rdx_a128_hi = (_1377 >> 31u) != 0u;
    uint _1378 = rdx_a128_hi ? rdx_hv_slot : min(_1377, 999999u);
    uint rdx_a128_off = min(rdx_a128_hi ? (_1377 << 4u) : _10.Load(min(_1377, 2097151u) << 2u), 2147483584u);
    float _1392 = asfloat(heap_bab(_1378).Load(rdx_a128_off));""",
        1,
    )

    anchor_a192 = "    uint _2673 = heap_bab(min(_2561, 999999u)).Load(1520u + _10.Load(min(_2561, 2097151u) << 2u)) & 31u;"
    assert anchor_a192 in src, "anchor_a192 not found"
    src = src.replace(
        anchor_a192,
        """    bool rdx_a192_hi = (_2561 >> 31u) != 0u;
    uint rdx_a192_slot = rdx_a192_hi ? rdx_hv_slot : min(_2561, 999999u);
    uint rdx_a192_base = rdx_a192_hi ? (_2561 << 4u) : _10.Load(min(_2561, 2097151u) << 2u);
    uint _2673 = heap_bab(rdx_a192_slot).Load(rdx_safe_raw_off(rdx_a192_base, 1520u)) & 31u;""",
        1,
    )

    anchor_b96_slot = "        uint _3101 = min(_3100, 999999u);"
    assert anchor_b96_slot in src, "anchor_b96_slot not found"
    src = src.replace(
        anchor_b96_slot,
        """        bool rdx_b96_hi = (_3100 >> 31u) != 0u;
        uint _3101 = rdx_b96_hi ? rdx_hv_slot : min(_3100, 999999u);""",
        1,
    )

    # 5. Control pre-tonemap vignette (L653-668, CB4(608)) with rdx_vignette_strength (H3)
    anchor_vig1 = "        float _2324 = asfloat(_1336);"
    assert anchor_vig1 in src, "anchor_vig1 not found"
    src = src.replace(
        anchor_vig1,
        "        float _2324 = asfloat(_1336);\n        if (rdx_flags > 0.5f && rdx_is_hdr) { _2324 *= saturate(rdx_vignette_strength); }",
        1,
    )

    # 5b. For MaskedLUTs variants (v8..v11): restore all 6 regional/cutscene/interior masked 3D LUTs
    # Verified bit-for-bit against v8_mlut.ll (L2134-3130) & v10_mlut_960.ll (L2217-3091)
    if has_mlut:
        ml_uv = "rdx_dm_uv" if has_dm else "float2(TEXCOORD.x, TEXCOORD.y)"
        anchor_mlut = """        uint _3207 = _10.Load(min(_3100, 2097151u) << 2u);
        if (int(heap_bab(_3101).Load(_3207)) < int(1u))
        {
            _3358 = asuint(_3132);
            _3359 = asuint(_3134);
            _3360 = asuint(_3136);
        }
        else
        {
            float4 _3189 = heap_tex3d(min(_9.Load(((_499 + 768u) >> 5u) << 2u), 999999u)).SampleLevel(_13, float3(mad(0.96969699859619140625f, _3132, 0.01515151560306549072265625f), mad(0.96969699859619140625f, _3134, 0.01515151560306549072265625f), mad(0.96969699859619140625f, _3136, 0.01515151560306549072265625f)), 0.0f);
            float _3223 = asfloat(heap_bab(_3101).Load(20u + _3207));
            float _3231 = asfloat(heap_bab(_3101).Load(24u + _3207));
            float _3263 = asfloat(heap_bab(_3101).Load(40u + _3207));
            float _3271 = asfloat(heap_bab(_3101).Load(44u + _3207));
            precise float _204 = _748 - asfloat(heap_bab(_3101).Load(16u + _3207));
            precise float _205 = _748 - _3231;
            precise float _206 = _204 * _3223;
            precise float _207 = (-0.0f) - asfloat(heap_bab(_3101).Load(28u + _3207));
            precise float _208 = _207 * _205;
            precise float _209 = (((_207 == 0.0f) || (_205 == 0.0f)) ? 0.0f : _208) + 1.0f;
            precise float _210 = asfloat((_3231 > _748) ? asuint(saturate(((_204 == 0.0f) || (_3223 == 0.0f)) ? 0.0f : _206)) : asuint(saturate(_209))) + asfloat(heap_bab(_3101).Load(32u + _3207));
            float _3304 = saturate(_210);
            precise float _211 = _748 - asfloat(heap_bab(_3101).Load(36u + _3207));
            precise float _212 = _211 * _3263;
            precise float _213 = _3189.y - _3134;
            precise float _214 = _3189.x - _3132;
            precise float _215 = _3189.z - _3136;
            float _3311 = mad(_213, _3304, _3134);
            float _3312 = mad(_214, _3304, _3132);
            float _3313 = mad(_215, _3304, _3136);
            float4 _3316 = heap_tex2d(min(_9.Load(((_499 + 1120u) >> 5u) << 2u), 999999u)).Sample(_13, """ + ml_uv + """);
            float _3318 = _3316.y;
            precise float _216 = _748 - _3271;
            precise float _217 = (-0.0f) - asfloat(heap_bab(_3101).Load(48u + _3207));
            precise float _218 = _217 * _216;
            precise float _219 = (((_217 == 0.0f) || (_216 == 0.0f)) ? 0.0f : _218) + 1.0f;
            float4 _3331 = heap_tex3d(min(_9.Load(((_499 + 192u) >> 5u) << 2u), 999999u)).SampleLevel(_13, float3(mad(0.96969699859619140625f, _3312, 0.01515151560306549072265625f), mad(0.96969699859619140625f, _3311, 0.01515151560306549072265625f), mad(0.96969699859619140625f, _3313, 0.01515151560306549072265625f)), 0.0f);
            precise float _220 = asfloat((_3271 > _748) ? asuint(saturate(((_211 == 0.0f) || (_3263 == 0.0f)) ? 0.0f : _212)) : asuint(saturate(_219))) + asfloat(heap_bab(_3101).Load(52u + _3207));
            float _3337 = saturate(_220);
            precise float _221 = 0.715200006961822509765625f * _3318;
            precise float _222 = _3331.y - _3311;
            precise float _223 = _3331.x - _3312;
            precise float _224 = _3331.z - _3313;
            float _3341 = mad(0.072200000286102294921875f, _3316.z, mad(0.2125999927520751953125f, _3316.x, (_3318 == 0.0f) ? 0.0f : _221));
            precise float _225 = _222 * _3337;
            bool _3343 = _3337 == 0.0f;
            precise float _226 = _223 * _3337;
            precise float _227 = _224 * _3337;
            _3358 = asuint(mad(((_223 == 0.0f) || _3343) ? 0.0f : _226, _3341, _3312));
            _3359 = asuint(mad(((_222 == 0.0f) || _3343) ? 0.0f : _225, _3341, _3311));
            _3360 = asuint(mad(((_224 == 0.0f) || _3343) ? 0.0f : _227, _3341, _3313));
        }"""
        assert anchor_mlut in src, "anchor_mlut not found"
        replacement_mlut = """        uint _3207 = rdx_b96_hi ? (_3100 << 4u) : _10.Load(min(_3100, 2097151u) << 2u);
        ByteAddressBuffer rdx_ml_cb = heap_bab(_3101);
        if (int(rdx_ml_cb.Load(min(_3207, 2147483584u))) < int(1u))
        {
            _3358 = asuint(_3132);
            _3359 = asuint(_3134);
            _3360 = asuint(_3136);
        }
        else
        {
            float3 ml_c = float3(_3132, _3134, _3136);
            float ml_gain = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 4u)));
            float3 ml_luma_rgb = heap_tex2d(min(_9.Load(((_499 + 224u) >> 5u) << 2u), 999999u)).Sample(_13, """ + ml_uv + """).xyz;
            float ml_luma = mad(0.072200000286102294921875f, ml_luma_rgb.z, mad(0.2125999927520751953125f, ml_luma_rgb.x, 0.715200006961822509765625f * ml_luma_rgb.y));
            float4 ml_m03 = saturate(ml_gain * heap_tex2d(min(_9.Load(((_499 + 352u) >> 5u) << 2u), 999999u)).Sample(_12, """ + ml_uv + """));
            float2 ml_m45 = saturate(ml_gain * heap_tex2d(min(_9.Load(((_499 + 416u) >> 5u) << 2u), 999999u)).Sample(_12, """ + ml_uv + """).xy);
            const uint ml_lut_offs[6] = { 640u, 512u, 1088u, 384u, 864u, 480u };
            const float ml_masks[6] = { ml_m03.x, ml_m03.y, ml_m03.z, ml_m03.w, ml_m45.x, ml_m45.y };
            [unroll]
            for (uint ml_i = 0u; ml_i < 6u; ++ml_i)
            {
                float ml_w = rdx_mul_legacy(ml_luma, ml_masks[ml_i]);
                if (ml_w != 0.0f)
                {
                    float3 ml_s = heap_tex3d(min(_9.Load(((_499 + ml_lut_offs[ml_i]) >> 5u) << 2u), 999999u)).SampleLevel(_13, mad(0.96969699859619140625f, ml_c, 0.01515151560306549072265625f), 0.0f).xyz;
                    uint ml_cb_o = 56u + ml_i * 20u;
                    float z0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, ml_cb_o + 0u)));
                    float s0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, ml_cb_o + 4u)));
                    float z1 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, ml_cb_o + 8u)));
                    float s1 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, ml_cb_o + 12u)));
                    float b0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, ml_cb_o + 16u)));
                    float dw = saturate(((z1 > _748) ? saturate(rdx_mul_legacy(_748 - z0, s0)) : saturate(rdx_mul_legacy(-s1, _748 - z1) + 1.0f)) + b0);
                    float3 ml_d = ml_s - ml_c;
                    ml_c = mad(float3(rdx_mul_legacy(ml_d.x, ml_w), rdx_mul_legacy(ml_d.y, ml_w), rdx_mul_legacy(ml_d.z, ml_w)), dw, ml_c);
                }
            }
            float ml_rem = saturate(1.0f - (ml_m03.x + ml_m03.y + ml_m03.z + ml_m03.w + ml_m45.x + ml_m45.y));
            float3 ml_base768 = heap_tex3d(min(_9.Load(((_499 + 768u) >> 5u) << 2u), 999999u)).SampleLevel(_13, mad(0.96969699859619140625f, ml_c, 0.01515151560306549072265625f), 0.0f).xyz;
            float z768_0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 16u)));
            float s768_0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 20u)));
            float z768_1 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 24u)));
            float s768_1 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 28u)));
            float b768   = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 32u)));
            float dw768  = saturate(((z768_1 > _748) ? saturate(rdx_mul_legacy(_748 - z768_0, s768_0)) : saturate(rdx_mul_legacy(-s768_1, _748 - z768_1) + 1.0f)) + b768);
            ml_c = mad(ml_base768 - ml_c, dw768, ml_c);

            float4 _3316 = heap_tex2d(min(_9.Load(((_499 + 1120u) >> 5u) << 2u), 999999u)).Sample(_13, """ + ml_uv + """);
            float ml_1120_luma = mad(0.072200000286102294921875f, _3316.z, mad(0.2125999927520751953125f, _3316.x, rdx_mul_legacy(0.715200006961822509765625f, _3316.y)));
            float3 ml_base192 = heap_tex3d(min(_9.Load(((_499 + 192u) >> 5u) << 2u), 999999u)).SampleLevel(_13, mad(0.96969699859619140625f, ml_c, 0.01515151560306549072265625f), 0.0f).xyz;
            float z192_0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 36u)));
            float s192_0 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 40u)));
            float z192_1 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 44u)));
            float s192_1 = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 48u)));
            float b192   = asfloat(rdx_ml_cb.Load(rdx_safe_raw_off(_3207, 52u)));
            float dw192  = saturate(((z192_1 > _748) ? saturate(rdx_mul_legacy(_748 - z192_0, s192_0)) : saturate(rdx_mul_legacy(-s192_1, _748 - z192_1) + 1.0f)) + b192);
            float ml_192_w = rdx_mul_legacy(ml_1120_luma, ml_rem);
            float3 ml_192_d = ml_base192 - ml_c;
            ml_c = mad(float3(rdx_mul_legacy(ml_192_d.x, dw192), rdx_mul_legacy(ml_192_d.y, dw192), rdx_mul_legacy(ml_192_d.z, dw192)), ml_192_w, ml_c);

            _3358 = asuint(ml_c.x);
            _3359 = asuint(ml_c.y);
            _3360 = asuint(ml_c.z);
        }"""
        src = src.replace(anchor_mlut, replacement_mlut, 1)
    else:
        # Non-MLUT variants (Plain, DM, NMB, NMBDM): decode BYTES_IN_HEAP (bit 31) and clamp offsets for B+96u
        b96_replacements = [
            ("        uint _3207 = _10.Load(min(_3100, 2097151u) << 2u);",
             "        uint _3207 = rdx_b96_hi ? (_3100 << 4u) : _10.Load(min(_3100, 2097151u) << 2u);"),
            ("        if (int(heap_bab(_3101).Load(_3207)) < int(1u))",
             "        if (int(heap_bab(_3101).Load(min(_3207, 2147483584u))) < int(1u))"),
            ("heap_bab(_3101).Load(16u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 16u))"),
            ("heap_bab(_3101).Load(20u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 20u))"),
            ("heap_bab(_3101).Load(24u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 24u))"),
            ("heap_bab(_3101).Load(28u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 28u))"),
            ("heap_bab(_3101).Load(32u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 32u))"),
            ("heap_bab(_3101).Load(36u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 36u))"),
            ("heap_bab(_3101).Load(40u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 40u))"),
            ("heap_bab(_3101).Load(44u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 44u))"),
            ("heap_bab(_3101).Load(48u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 48u))"),
            ("heap_bab(_3101).Load(52u + _3207)", "heap_bab(_3101).Load(rdx_safe_raw_off(_3207, 52u))"),
        ]
        for old, new in b96_replacements:
            assert old in src, f"B+96 anchor not found: {old}"
            src = src.replace(old, new, 1)

    # 6. Pre-tonemap RenoDX tone mapping & grading inside HDR LUT path (C3, C4, H1, H2, M1-M5, L1-L2)
    anchor2 = """        float4 _3404 = heap_tex3d(min(_9.Load(((_499 + 992u) >> 5u) << 2u), 999999u)).SampleLevel(_13, float3(mad(_3374, mad(0.071428574621677398681640625f, log2(mad(0.180000007152557373046875f, exp2(_232), 1.0000000116860974230803549289703e-07f)), 0.59508669376373291015625f), _3376), mad(_3374, mad(0.071428574621677398681640625f, log2(mad(0.180000007152557373046875f, exp2(_233), 1.0000000116860974230803549289703e-07f)), 0.59508669376373291015625f), _3376), mad(_3374, mad(0.071428574621677398681640625f, log2(mad(0.180000007152557373046875f, exp2(_234), 1.0000000116860974230803549289703e-07f)), 0.59508669376373291015625f), _3376)), 0.0f);
        _3412 = asuint(_3404.x);
        _3413 = asuint(_3404.y);
        _3414 = asuint(_3404.z);"""
    assert anchor2 in src, "anchor2 not found"

    replacement2 = """        uint rdx_lut_slot = min(_9.Load(((_499 + 992u) >> 5u) << 2u), 999999u);
        float4 _3404 = heap_tex3d(rdx_lut_slot).SampleLevel(_13, float3(mad(_3374, mad(0.071428574621677398681640625f, log2(mad(0.180000007152557373046875f, exp2(_232), 1.0000000116860974230803549289703e-07f)), 0.59508669376373291015625f), _3376), mad(_3374, mad(0.071428574621677398681640625f, log2(mad(0.180000007152557373046875f, exp2(_233), 1.0000000116860974230803549289703e-07f)), 0.59508669376373291015625f), _3376), mad(_3374, mad(0.071428574621677398681640625f, log2(mad(0.180000007152557373046875f, exp2(_234), 1.0000000116860974230803549289703e-07f)), 0.59508669376373291015625f), _3376)), 0.0f);
        float3 rdx_out = _3404.xyz;
        if (rdx_flags > 0.5f && rdx_is_hdr)
        {
            int rdx_tm = (int)round(rdx_tone_map_type);
            bool rdx_vanilla_dirty =
                (abs(rdx_exposure - 1.0f) > 0.001f) ||
                (abs(rdx_highlights - 1.0f) > 0.001f) ||
                (abs(rdx_shadows - 1.0f) > 0.001f) ||
                (abs(rdx_contrast - 1.0f) > 0.001f) ||
                (abs(rdx_saturation - 1.0f) > 0.001f) ||
                (abs(rdx_highlight_saturation - 1.0f) > 0.001f) ||
                (rdx_blowout > 0.001f) ||
                (rdx_flare > 0.001f) ||
                (abs(rdx_game_nits - 203.0f) > 0.5f);

            if (rdx_tm != 0 || rdx_vanilla_dirty)
            {
                // PS_Composite HDR output is always direct linear AP1 nits (1.0 = 1.0 cd/m^2,
                // verified by 6c948c6e PQ encode multiplying by 1e-4). Using exact 1.0 avoids any
                // discontinuous scale jump if LUT2 darkens during fades or overlays.
                const float rdx_units_per_nit = 1.0f;

                // Clamp effective paper white <= target peak so GameNits > PeakNits cannot exceed PeakNits (M1)
                float rdx_eff_peak = max(rdx_peak_nits, 100.0f);
                float rdx_eff_game = clamp(rdx_game_nits, 50.0f, rdx_eff_peak);
                float rdx_pw_units = rdx_eff_game * rdx_units_per_nit;
                float rdx_peak_ratio = max(rdx_eff_peak / rdx_eff_game, 1.0f);
                float rdx_base_pw = 203.0f * rdx_units_per_nit;
                float3 rdx_vanilla = rdx_sanitize(rdx_out) / max(rdx_base_pw, 1e-4f);

                if (rdx_tm == 0)
                {
                    // Vanilla mode with user grading overrides
                    float3 rdx_norm = rdx_apply_user_grading(rdx_vanilla, rdx_peak_ratio);
                    if (rdx_blowout > 0.001f)
                    {
                        float y_v = max(rdx_luma(rdx_norm), 0.0f);
                        float tv = saturate((y_v - 0.18f) / max(rdx_peak_ratio - 0.18f, 0.1f));
                        rdx_norm = lerp(rdx_norm, float3(y_v, y_v, y_v), saturate(rdx_blowout * tv * tv));
                    }
                    rdx_out = clamp(rdx_norm, 0.0f, rdx_peak_ratio) * rdx_pw_units;
                }
                else
                {
                    // LUT2-anchored RenoDX HDR Upgrade:
                    // Preserve 100% of the game's LUT1+LUT2 chromaticity, dynamic LUT transitions,
                    // menu grading, and ACES highlight desaturation (rdx_vanilla), while smoothly
                    // un-compressing LUT2's highlight shoulder above y_van > 0.5 using pre-LUT2 linear
                    // scene energy so RenoDRT/ACES/DICE/Reinhard can scale peaks cleanly up to true
                    // rdx_peak_nits (200-4000 nits) with clean dynamic transitions.
                    float3 rdx_ungraded = rdx_sanitize(float3(asfloat(_3087), asfloat(_3086), asfloat(_3088)));
                    float3 rdx_pre_lut2 = rdx_sanitize(float3(0.18f * exp2(_232), 0.18f * exp2(_233), 0.18f * exp2(_234)) - 0.00310505204834044f);

                    float rdx_y_ug = rdx_luma(rdx_ungraded);
                    float rdx_y_gr = rdx_luma(rdx_pre_lut2);
                    float rdx_y_van = rdx_luma(rdx_vanilla);

                    // Beyond LUT1's 14-stop ceiling (~16..48), smoothly restore ungraded specular peak energy
                    float rdx_y_lin = rdx_y_gr;
                    if (rdx_y_ug > 16.0f && rdx_y_ug > rdx_y_gr)
                    {
                        rdx_y_lin = lerp(rdx_y_gr, rdx_y_ug, smoothstep(16.0f, 48.0f, rdx_y_ug));
                    }

                    // Probe LUT2's actual neutral diffuse-white scale (at scene 1.0) and ceiling peak
                    // on the current frame (2 constant texel fetches = L1 cache hit across all pixels).
                    float rdx_uv_w1 = mad(_3374, 0.59508669376373291015625f, _3376);
                    float rdx_lut_w1 = rdx_luma(rdx_sanitize(heap_tex3d(rdx_lut_slot).SampleLevel(_13, float3(rdx_uv_w1, rdx_uv_w1, rdx_uv_w1), 0.0f).xyz)) / max(rdx_base_pw, 1e-4f);
                    float rdx_lut_peak = rdx_luma(rdx_sanitize(heap_tex3d(rdx_lut_slot).SampleLevel(_13, float3(1.0f, 1.0f, 1.0f), 0.0f).xyz)) / max(rdx_base_pw, 1e-4f);

                    // Exposure-match pre-LUT2 linear luminance to LUT2's exact 1.0 diffuse-white output
                    // so we never apply a +1 EV blow-out on mid-bright surfaces or transition flashes.
                    float rdx_y_lin_matched = rdx_y_lin * clamp(rdx_lut_w1, 0.1f, 1.5f);

                    // Un-compress ONLY LUT2's upper highlight ceiling (> 65% of LUT2's own peak,
                    // e.g. > ~500 nits on an 800-nit display) so normal sunlit surfaces, dynamic LUT2
                    // transitions, and menu grading stay 100% intact while true speculars scale to peak.
                    float rdx_sh_lo = max(rdx_lut_peak * 0.65f, 1.5f);
                    float rdx_sh_hi = max(rdx_lut_peak * 0.95f, rdx_sh_lo + 0.15f);
                    float rdx_max_uncomp = clamp(max(rdx_peak_ratio / max(rdx_lut_peak, 1.0f) * 1.5f, 4.0f), 4.0f, 16.0f);
                    float3 rdx_graded_hdr = rdx_vanilla;
                    if (rdx_lut_peak > 1.5f && rdx_y_van > rdx_sh_lo && rdx_y_lin_matched > rdx_y_van)
                    {
                        float rdx_uncomp_w = smoothstep(rdx_sh_lo, rdx_sh_hi, rdx_y_van);
                        float rdx_y_restored = lerp(rdx_y_van, rdx_y_lin_matched, rdx_uncomp_w);
                        rdx_graded_hdr = rdx_vanilla * min(rdx_y_restored / rdx_y_van, rdx_max_uncomp);
                    }

                    float3 rdx_scene = lerp(rdx_ungraded, rdx_graded_hdr, saturate(rdx_color_grade_strength));

                    // Apply RenoDX grading before tone mapping
                    rdx_scene = rdx_apply_user_grading(rdx_scene, rdx_peak_ratio);

                    float3 rdx_mapped;
                    if (rdx_tm == 1)
                        rdx_mapped = rdx_tonemap_renodrt(rdx_scene, rdx_peak_ratio, rdx_blowout, rdx_hue_correction);
                    else if (rdx_tm == 2)
                        rdx_mapped = rdx_tonemap_aces(rdx_scene, rdx_peak_ratio, rdx_blowout, rdx_hue_correction);
                    else if (rdx_tm == 3)
                        rdx_mapped = rdx_tonemap_dice(rdx_scene, rdx_peak_ratio, rdx_blowout, rdx_hue_correction);
                    else
                        rdx_mapped = rdx_tonemap_reinhard(rdx_scene, rdx_peak_ratio, rdx_blowout, rdx_hue_correction);

                    rdx_out = rdx_mapped * rdx_pw_units;
                }
            }
        }
        _3412 = asuint(rdx_out.x);
        _3413 = asuint(rdx_out.y);
        _3414 = asuint(rdx_out.z);"""
    src = src.replace(anchor2, replacement2, 1)

    # 7. Short-circuit post-tonemap Reinhard HDR vignette when vignette_strength <= 0.001 (H3)
    # and scale smoothly when 0.001 < vignette_strength < 1.0
    anchor_vig2_if = "    if (asuint(_3449) == 0u)"
    assert anchor_vig2_if in src, "anchor_vig2_if not found"
    src = src.replace(
        anchor_vig2_if,
        "    if ((asuint(_3449) == 0u) || (rdx_flags > 0.5f && rdx_is_hdr && rdx_vignette_strength <= 0.001f))",
        1,
    )

    anchor3 = "        float _3567 = ((_3449 == 0.0f) || (_3561 == 0.0f)) ? 0.0f : _246;"
    assert anchor3 in src, "anchor3 not found"
    replacement3 = "        float _3567 = ((_3449 == 0.0f) || (_3561 == 0.0f)) ? 0.0f : _246;\n        if (rdx_flags > 0.5f && rdx_is_hdr) { _3567 *= saturate(rdx_vignette_strength); }"
    src = src.replace(anchor3, replacement3, 1)

    return src


# Clean, bit-accurate HLSL implementation of the final display output shader (6c948c6e56430fb7)
# with optional C2 Reinhard highlight-shoulder bypass when RenoDX tone mapping is active.
PQ_6C94_HLSL = r"""
cbuffer UserData : register(b0, space0) { uint4 ud[3]; };
ByteAddressBuffer _t252 : register(t252, space1);
ByteAddressBuffer _t253 : register(t253, space1);
SamplerState _s0 : register(s0, space0);

cbuffer RenoDXConfig : register(b13, space50)
{
    float rdx_tone_map_type;
    float rdx_peak_nits;
    float rdx_game_nits;
    uint  rdx_heap_view_slot;
    float rdx_exposure;
    float rdx_highlights;
    float rdx_shadows;
    float rdx_contrast;
    float rdx_saturation;
    float rdx_highlight_saturation;
    float rdx_blowout;
    float rdx_flare;
    float rdx_hue_correction;
    float rdx_color_grade_strength;
    float rdx_vignette_strength;
    float rdx_flags;
};

struct PSInput
{
    float4 pos : SV_Position;
    float4 col : COLOR0;
    float2 uv  : TEXCOORD0;
};

float safe_pow(float x, float e)
{
    return (x > 0.0f) ? pow(x, e) : 0.0f;
}

uint safe_raw_off(uint base_off, uint field_off)
{
    uint sum = base_off + field_off;
    return min((sum < base_off) ? field_off : sum, 2147483584u);
}

float sdr_srgb_encode(float x, float gamma, float off)
{
    float a = off + 1.0f;
    float thr = pow((off * gamma) / max(a * (gamma - 1.0f), 1e-6f), gamma);
    if (x < thr)
    {
        float k1 = pow((gamma - 1.0f) / max(off, 1e-6f), gamma - 1.0f);
        float k2 = pow(a / max(gamma, 1e-6f), gamma);
        return x * k1 * k2;
    }
    return a * safe_pow(x, 1.0f / max(gamma, 1e-6f)) - off;
}

float4 main(PSInput input) : SV_Target0
{
    uint tblA = ud[2].x;
    uint rdx_hv_slot = (rdx_heap_view_slot > 0u) ? rdx_heap_view_slot : 606783u;

    // 1. Sample linear AP1 input buffer (Game + UI) at table A + 64
    uint src_slot = min(_t252.Load(min(((tblA + 64u) >> 5u) << 2u, 2147483584u)), 999999u);
    Texture2D<float4> src_tex = ResourceDescriptorHeap[src_slot];
    float4 src = src_tex.SampleLevel(_s0, input.uv, 0.0f);

    // 2. Load calibration CB at table A + 96
    uint cb1_w = _t252.Load(min(((tblA + 96u) >> 5u) << 2u, 2147483584u));
    bool cb1_hi = (cb1_w >> 31u) != 0u;
    uint cb1_slot = cb1_hi ? rdx_hv_slot : min(cb1_w, 999999u);
    uint cb1_base = cb1_hi ? (cb1_w << 4u) : 0u;
    ByteAddressBuffer cb1 = ResourceDescriptorHeap[cb1_slot];

    float black_pt   = asfloat(cb1.Load4(min(cb1_base + 112u, 2147483584u))).z;
    float gain       = asfloat(cb1.Load4(min(cb1_base + 128u, 2147483584u))).w;
    float contrast_s = asfloat(cb1.Load4(min(cb1_base + 144u, 2147483584u))).y;
    float4 row80     = asfloat(cb1.Load4(min(cb1_base +  80u, 2147483584u)));
    float max_nits_m = row80.y;
    float knee_frac  = row80.w;
    float slope_s    = asfloat(cb1.Load4(min(cb1_base +  96u, 2147483584u))).x;

    // Linear calibration transform
    float3 c = max(mad(contrast_s, mad(gain, src.rgb, -black_pt), black_pt), 0.0f);

    // 3. Load display output CB at table A + 0 (raw view with t253 shift when bit 31 == 0)
    uint cb0_w = _t252.Load(min((tblA >> 5u) << 2u, 2147483584u));
    bool cb0_hi = (cb0_w >> 31u) != 0u;
    uint cb0_slot = cb0_hi ? rdx_hv_slot : min(cb0_w, 999999u);
    uint cb0_shift = _t253.Load(min(min(cb0_w, 2097151u) << 2u, 2147483584u));
    uint cb0_base = cb0_hi ? (cb0_w << 4u) : cb0_shift;
    ByteAddressBuffer cb0 = ResourceDescriptorHeap[cb0_slot];

    uint xfer_mode = cb0.Load(safe_raw_off(cb0_base, 88u));
    uint do_d65    = cb0.Load(safe_raw_off(cb0_base, 92u));

    // 4. Bypass downstream Reinhard highlight shoulder (C2: 800 -> 760 nit cap) only in HDR modes (M2)
    //    when RenoDX tone mapping is active. UI peaks (~200-300 nits) are well below the 0.9*M knee.
    bool bypass_shoulder = (xfer_mode >= 2u) && (rdx_flags > 0.5f) && (rdx_tone_map_type > 0.5f);
    if (!bypass_shoulder)
    {
        float knee = max_nits_m * knee_frac;
        float headroom = max(9.999999975e-07f, max_nits_m - knee);
        float y = 0.2722287178f * c.r + 0.6740816832f * c.g + 0.05368952081f * c.b;
        float over = max(0.0f, y - knee);
        float y_out = min(y, knee) + over / mad(over / headroom, slope_s, 1.0f);
        c *= (y_out / max(9.999999975e-07f, y));
    }

    // 5. AP1 (ACEScg, D60) -> CIE XYZ (D60)
    float3 xyz = float3(
        0.6624541283f  * c.r + 0.1340042055f  * c.g + 0.1561876833f  * c.b,
        0.2722287178f  * c.r + 0.6740816832f  * c.g + 0.05368952081f * c.b,
        -0.00557465991f * c.r + 0.004060729872f * c.g + 1.010339022f   * c.b
    );

    // Optional Bradford chromatic adaptation D60 -> D65
    if (do_d65 != 0u)
    {
        xyz = float3(
             0.9872239828f   * xyz.x - 0.006113269832f * xyz.y + 0.01595330052f  * xyz.z,
            -0.007598360069f * xyz.x + 1.001860023f    * xyz.y + 0.005330020096f * xyz.z,
             0.003072570078f * xyz.x - 0.005095949862f * xyz.y + 1.081680059f    * xyz.z
        );
    }

    // 6. Output primaries matrix (cb0[0..32], e.g. XYZ D65 -> BT.2020)
    float m00 = asfloat(cb0.Load(safe_raw_off(cb0_base,  0u)));
    float m01 = asfloat(cb0.Load(safe_raw_off(cb0_base,  4u)));
    float m02 = asfloat(cb0.Load(safe_raw_off(cb0_base,  8u)));
    float m10 = asfloat(cb0.Load(safe_raw_off(cb0_base, 12u)));
    float m11 = asfloat(cb0.Load(safe_raw_off(cb0_base, 16u)));
    float m12 = asfloat(cb0.Load(safe_raw_off(cb0_base, 20u)));
    float m20 = asfloat(cb0.Load(safe_raw_off(cb0_base, 24u)));
    float m21 = asfloat(cb0.Load(safe_raw_off(cb0_base, 28u)));
    float m22 = asfloat(cb0.Load(safe_raw_off(cb0_base, 32u)));

    float3 out_rgb = float3(
        m00 * xyz.x + m01 * xyz.y + m02 * xyz.z,
        m10 * xyz.x + m11 * xyz.y + m12 * xyz.z,
        m20 * xyz.x + m21 * xyz.y + m22 * xyz.z
    );

    // 7. Transfer function encoding
    float3 enc = out_rgb;
    if (xfer_mode == 3u)
    {
        // HDR10 ST.2084 PQ (BT.2020, 10000 nits)
        float3 n = max(out_rgb, 0.0f) * 9.999999747e-05f;
        float3 p = float3(
            safe_pow(n.r, 0.1593017578f),
            safe_pow(n.g, 0.1593017578f),
            safe_pow(n.b, 0.1593017578f)
        );
        float3 num = mad(18.8515625f, p, 0.8359375f);
        float3 den = mad(18.6875f, p, 1.0f);
        float3 ratio = num / den;
        enc = float3(
            safe_pow(ratio.r, 78.84375f),
            safe_pow(ratio.g, 78.84375f),
            safe_pow(ratio.b, 78.84375f)
        );
    }
    else if (xfer_mode == 2u)
    {
        // scRGB linear FP16
        float s00 = asfloat(cb0.Load(safe_raw_off(cb0_base, 36u)));
        float s01 = asfloat(cb0.Load(safe_raw_off(cb0_base, 40u)));
        float s02 = asfloat(cb0.Load(safe_raw_off(cb0_base, 44u)));
        float s10 = asfloat(cb0.Load(safe_raw_off(cb0_base, 48u)));
        float s11 = asfloat(cb0.Load(safe_raw_off(cb0_base, 52u)));
        float s12 = asfloat(cb0.Load(safe_raw_off(cb0_base, 56u)));
        float s20 = asfloat(cb0.Load(safe_raw_off(cb0_base, 60u)));
        float s21 = asfloat(cb0.Load(safe_raw_off(cb0_base, 64u)));
        float s22 = asfloat(cb0.Load(safe_raw_off(cb0_base, 68u)));
        float lo  = asfloat(cb0.Load(safe_raw_off(cb0_base, 72u)));
        float hi  = asfloat(cb0.Load(safe_raw_off(cb0_base, 76u)));

        float3 sc = max(mad(out_rgb, hi - lo, lo), 0.0f);
        float3 sc_xyz = float3(
            s00 * sc.r + s01 * sc.g + s02 * sc.b,
            s10 * sc.r + s11 * sc.g + s12 * sc.b,
            s20 * sc.r + s21 * sc.g + s22 * sc.b
        );
        float3 rec709 = float3(
             3.240969419f  * sc_xyz.x - 1.53738296f   * sc_xyz.y - 0.4986107647f * sc_xyz.z,
            -0.9692438841f * sc_xyz.x + 1.87596786f   * sc_xyz.y + 0.04155509919f * sc_xyz.z,
             0.0556300208f * sc_xyz.x - 0.2039768398f * sc_xyz.y + 1.056971312f  * sc_xyz.z
        );
        enc = rec709 / min(80.0f, hi);
    }
    else if (xfer_mode == 1u)
    {
        // sRGB
        float gamma = asfloat(cb0.Load(safe_raw_off(cb0_base, 80u)));
        float off   = asfloat(cb0.Load(safe_raw_off(cb0_base, 84u)));
        float3 s = saturate(out_rgb);
        enc = float3(
            sdr_srgb_encode(s.r, gamma, off),
            sdr_srgb_encode(s.g, gamma, off),
            sdr_srgb_encode(s.b, gamma, off)
        );
    }
    else if (xfer_mode == 0u)
    {
        // Pure gamma
        float gamma = asfloat(cb0.Load(safe_raw_off(cb0_base, 80u)));
        float3 s = saturate(out_rgb);
        float inv_g = 1.0f / max(gamma, 1e-6f);
        enc = float3(safe_pow(s.r, inv_g), safe_pow(s.g, inv_g), safe_pow(s.b, inv_g));
    }

    // 8. Blue-noise dither (table A + 128 CB & table A + 32 Texture2DArray)
    uint cb2_w = _t252.Load(min(((tblA + 128u) >> 5u) << 2u, 2147483584u));
    bool cb2_hi = (cb2_w >> 31u) != 0u;
    uint cb2_slot = cb2_hi ? rdx_hv_slot : min(cb2_w, 999999u);
    uint cb2_base = cb2_hi ? (cb2_w << 4u) : 0u;
    ByteAddressBuffer cb2 = ResourceDescriptorHeap[cb2_slot];
    uint4 dither_cfg = cb2.Load4(min(cb2_base + 32u, 2147483584u));
    if (dither_cfg.x != 0u)
    {
        uint frame_idx = cb2.Load4(min(cb2_base + 80u, 2147483584u)).w;
        int2 px = int2(uint2(input.pos.xy) & 63u);
        int slice = (dither_cfg.y != 0u) ? int(frame_idx & 31u) : 31;
        uint bn_slot = min(_t252.Load(min(((tblA + 32u) >> 5u) << 2u, 2147483584u)), 999999u);
        Texture2DArray<float4> bn_tex = ResourceDescriptorHeap[bn_slot];
        float n = mad(bn_tex.Load(int4(px, slice, 0)).x, 2.0f, -1.0f);
        if (dither_cfg.z != 0u)
        {
            float sgn = (n > 0.0f) ? 1.0f : ((n < 0.0f) ? -1.0f : 0.0f);
            n = (1.0f - sqrt(max(1.0f - abs(n), 0.0f))) * sgn;
        }
        enc = mad(asfloat(dither_cfg.w), n, enc);
    }

    return float4(enc, src.a);
}
"""


def compile_hlsl(hlsl_text: str, name: str) -> bytes:
    out_hlsl = os.path.join(BASE, "hdr_shaders", f"{name}.pixel.hlsl")
    out_dxil = os.path.join(BASE, "hdr_shaders", f"{name}.pixel.dxil")
    with open(out_hlsl, "w", encoding="utf-8") as f:
        f.write(hlsl_text)
    cmd = [DXC, "-T", "ps_6_6", "-E", "main", "-O3", "-Fo", out_dxil, out_hlsl]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"DXC FAILED for {name}:")
        print("STDOUT:", res.stdout)
        print("STDERR:", res.stderr)
        raise SystemExit(res.returncode)
    data = open(out_dxil, "rb").read()
    print(f"Compiled {name}: {len(data)} bytes {res.stderr.strip()}")
    return data


variants = [
    ("kRenoDxCompPlain",     "7c649c422f6208e4_renodx_plain",      False, False, False),
    ("kRenoDxCompDM",        "7c649c422f6208e4_renodx_dm",         True,  False, False),
    ("kRenoDxCompNMB",       "7c649c422f6208e4_renodx_nmb",        False, True,  False),
    ("kRenoDxCompNMBDM",     "7c649c422f6208e4_renodx_nmbdm",      True,  True,  False),
    ("kRenoDxCompMLUT",      "7c649c422f6208e4_renodx_mlut",       False, False, True),
    ("kRenoDxCompMLUTDM",    "7c649c422f6208e4_renodx_mlut_dm",    True,  False, True),
    ("kRenoDxCompMLUTNMB",   "7c649c422f6208e4_renodx_mlut_nmb",   False, True,  True),
    ("kRenoDxCompMLUTNMBDM", "7c649c422f6208e4_renodx_mlut_nmbdm", True,  True,  True),
]

compiled = {}
for sym, fname, has_dm, has_nmb, has_mlut in variants:
    hlsl = build_composite_variant(has_dm, has_nmb, has_mlut)
    compiled[sym] = compile_hlsl(hlsl, fname)

compiled["kRenoDxPq6c94"] = compile_hlsl(PQ_6C94_HLSL, "6c948c6e56430fb7_renodx")

if os.path.isfile(ORIG_7C64_DXIL):
    orig_7c64 = open(ORIG_7C64_DXIL, "rb").read()
    len_7c64, h_7c64 = len_7c64, fnv1a64(orig_7c64)
else:
    len_7c64, h_7c64 = 22124, 0x2368ED899165494C

if os.path.isfile(ORIG_6C94_DXIL):
    orig_6c94 = open(ORIG_6C94_DXIL, "rb").read()
    len_6c94, h_6c94 = len_6c94, fnv1a64(orig_6c94)
else:
    len_6c94, h_6c94 = 10853, 0x95E2AD4A4D9B03C1

print(f"Reference 7c649c422f6208e4: {len_7c64} bytes, FNV1a64 = 0x{h_7c64:016X}")
print(f"Reference 6c948c6e56430fb7: {len_6c94} bytes, FNV1a64 = 0x{h_6c94:016X}")

with open(OUT_HDR, "w", encoding="utf-8") as f:
    f.write("#pragma once\n#include <cstddef>\n#include <cstdint>\n\n")
    f.write("// Shader match targets: shader-replace 7c649c422f6208e4, all 12 translated PS_Composite* variants,\n")
    f.write("// and final PQ output shader 6c948c6e56430fb7 (plus universal ISG1/OSG1 signature fallbacks).\n")
    f.write(f"static constexpr size_t   kOrig7c64Size = {len_7c64}u;\n")
    f.write(f"static constexpr uint64_t kOrig7c64Hash = 0x{h_7c64:016X}ULL;\n")
    f.write(f"static constexpr size_t   kOrig6c94Size = {len_6c94}u;\n")
    f.write(f"static constexpr uint64_t kOrig6c94Hash = 0x{h_6c94:016X}ULL;\n\n")
    f.write("// Exact ISG1/OSG1 chunk hashes unique to PS_Composite* (0 false positives in 50,142 shaders)\n")
    f.write("static constexpr uint64_t kCompIsg1Hash    = 0x4D236D99DDA01890ULL; // larp-shader translated\n")
    f.write("static constexpr uint64_t kCompOsg1Hash    = 0xF6A2D634682BDFF1ULL; // larp-shader translated\n")
    f.write("static constexpr uint64_t kCompDxcIsg1Hash = 0x78CC02FE2276B079ULL; // dxc shader-replace (1.2.1 / 1.2.2 / 1.2.3+)\n")
    f.write("static constexpr uint64_t kCompDxcOsg1Hash = 0x55E011B9D35F6FBBULL; // dxc shader-replace\n")
    f.write("// Exact ISG1/OSG1 chunk hashes unique to 6c948c6e56430fb7 in [8000..16000] bytes (0 false positives in 50,142 shaders)\n")
    f.write("static constexpr uint64_t kPqIsg1Hash      = 0x1C448B4AD7EDC44BULL; // larp-shader translated\n")
    f.write("static constexpr uint64_t kPqOsg1Hash      = 0xF6A2D634682BDFF1ULL; // larp-shader translated\n")
    f.write("static constexpr uint64_t kPqDxcIsg1Hash   = 0x98EE15B3E36C9872ULL; // dxc shader-replace\n")
    f.write("static constexpr uint64_t kPqDxcOsg1Hash   = 0x55E011B9D35F6FBBULL; // dxc shader-replace\n\n")
    f.write("struct KnownPqShader {\n")
    f.write("    uint32_t size;\n")
    f.write("    uint64_t hash;\n")
    f.write("};\n\n")
    f.write("static constexpr KnownPqShader kKnownPqShaders[] = {\n")
    f.write(f"    {{ {len_6c94:5d}u, 0x{h_6c94:016X}ULL }}, // larp-dilih 6c948c6e56430fb7\n")
    f.write("    { 11027u, 0x0017EF1B31D6A59AULL }, // standard larp / cnf 6c948c6e56430fb7\n")
    f.write("};\n\n")
    f.write("// Variant flags: bit 0 = DM (+960 distortion UV), bit 1 = NMB (+320 foreground layer), bit 2 = MaskedLUTs (6 extra 3D LUTs)\n")
    f.write("struct KnownCompositeShader {\n")
    f.write("    uint32_t size;\n")
    f.write("    uint64_t hash;\n")
    f.write("    uint8_t  variant_flags;\n")
    f.write("};\n\n")
    f.write("static constexpr KnownCompositeShader kKnownCompositeShaders[] = {\n")
    f.write(f"    {{ {len_7c64:5d}u, 0x{h_7c64:016X}ULL, 0u }}, // shader-replace 7c649c422f6208e4\n")
    f.write("    // larp-dilih translated PS_Composite* (12 variants)\n")
    f.write("    { 25860u, 0x7E1966883138E414ULL, 0u }, // Plain\n")
    f.write("    { 25864u, 0x6260A027514EBE50ULL, 1u }, // DM\n")
    f.write("    { 25972u, 0x25B6AAA72A87FDA1ULL, 2u }, // NMB\n")
    f.write("    { 26368u, 0xF6D99CE629D52F2FULL, 3u }, // NMBDM\n")
    f.write("    { 30944u, 0x33720C50ED30EE7BULL, 0u }, // Noise\n")
    f.write("    { 31056u, 0x9DA9B2F467AEA648ULL, 2u }, // Noise + NMB\n")
    f.write("    { 31296u, 0xE63C6BAE1645FB72ULL, 1u }, // Noise + DM\n")
    f.write("    { 31496u, 0xCE001F4BBC4934EFULL, 3u }, // Noise + NMBDM\n")
    f.write("    { 37080u, 0x112616BB154389AEULL, 4u }, // MaskedLUTs\n")
    f.write("    { 37180u, 0x8C527B3970A08FFAULL, 6u }, // MaskedLUTs + NMB\n")
    f.write("    { 37428u, 0xD683689B553102E0ULL, 5u }, // MaskedLUTs + DM\n")
    f.write("    { 37636u, 0xBB99934D65555842ULL, 7u }, // MaskedLUTs + NMBDM\n")
    f.write("    // standard larp / cnf translated PS_Composite* (12 variants)\n")
    f.write("    { 26728u, 0x29FA5E9E0054A720ULL, 0u }, // Plain\n")
    f.write("    { 26728u, 0x289D405B17C98D28ULL, 1u }, // DM\n")
    f.write("    { 26836u, 0x7802C4F83A3D5C42ULL, 2u }, // NMB\n")
    f.write("    { 27236u, 0xB677D4C47286810EULL, 3u }, // NMBDM\n")
    f.write("    { 31800u, 0xBA44323389EE205AULL, 0u }, // Noise\n")
    f.write("    { 31904u, 0xFFA10554C3FA0B7DULL, 2u }, // Noise + NMB\n")
    f.write("    { 32148u, 0xAD0CE513E672FB8DULL, 1u }, // Noise + DM\n")
    f.write("    { 32348u, 0xE90561160592ACDCULL, 3u }, // Noise + NMBDM\n")
    f.write("    { 37932u, 0x21473DEE06B633F4ULL, 4u }, // MaskedLUTs\n")
    f.write("    { 38024u, 0x8D977899D22427B3ULL, 6u }, // MaskedLUTs + NMB\n")
    f.write("    { 38284u, 0xFAE62A559F8B07E3ULL, 5u }, // MaskedLUTs + DM\n")
    f.write("    { 38488u, 0xD624B8F96A58E312ULL, 7u }, // MaskedLUTs + NMBDM\n")
    f.write("    // larp-dilih 1.2.2 translated PS_Composite* with LARP_NO_VIGNETTE=1 (12 variants)\n")
    f.write("    { 24204u, 0xDCC3090284705959ULL, 0u }, // Plain\n")
    f.write("    { 24208u, 0xFC29E82821869DA6ULL, 1u }, // DM\n")
    f.write("    { 24320u, 0xD772744429213460ULL, 2u }, // NMB\n")
    f.write("    { 24712u, 0xC2865C9574016AD8ULL, 3u }, // NMBDM\n")
    f.write("    { 29284u, 0xA06A235BC0462225ULL, 0u }, // Noise\n")
    f.write("    { 29408u, 0x4FA53F4A8E8E7556ULL, 2u }, // Noise + NMB\n")
    f.write("    { 29640u, 0xB9C749D9D9F9FD6DULL, 1u }, // Noise + DM\n")
    f.write("    { 29836u, 0x6CCFD78DB5E000B7ULL, 3u }, // Noise + NMBDM\n")
    f.write("    { 35428u, 0xC4B8D048017DB54CULL, 4u }, // MaskedLUTs\n")
    f.write("    { 35532u, 0x76B3E956C91127C1ULL, 6u }, // MaskedLUTs + NMB\n")
    f.write("    { 35780u, 0xC8FE9F9A80DC001DULL, 5u }, // MaskedLUTs + DM\n")
    f.write("    { 35984u, 0x4FD43432D6A6DF75ULL, 7u }, // MaskedLUTs + NMBDM\n")
    f.write("};\n\n")

    all_syms = [
        "kRenoDxCompPlain", "kRenoDxCompDM", "kRenoDxCompNMB", "kRenoDxCompNMBDM",
        "kRenoDxCompMLUT", "kRenoDxCompMLUTDM", "kRenoDxCompMLUTNMB", "kRenoDxCompMLUTNMBDM",
        "kRenoDxPq6c94",
    ]
    for sym in all_syms:
        blob = compiled[sym]
        f.write(f"static constexpr uint8_t {sym}[{len(blob)}] = {{\n")
        for i in range(0, len(blob), 16):
            chunk = ", ".join(f"0x{b:02X}" for b in blob[i:i + 16])
            f.write(f"    {chunk},\n")
        f.write("};\n\n")

print(f"Wrote {OUT_HDR}")

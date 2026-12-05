# C4 mobile GUI grounding

C4 detects the actionable foreground controls on a portrait screenshot. An open modal contributes one dismiss target. An ordinary page contributes its profile entry and any visible check-in action or completed badge. Box coordinates are normalized to the original screenshot.

| ID | Class | Examples |
|---|---|---|
| 0 | `MODAL_DISMISS` | Upper or lower circular cross, splash skip capsule, secondary dialog action |
| 1 | `NAV_PROFILE_TAB` | Account tab or drawer avatar |
| 2 | `CHECKIN_TRIGGER` | Claim capsule, floating reward, daily calendar cell |
| 3 | `SIGNED_BADGE` | Completed state with a disabled appearance and checkmark |

## Run on Colab

Upload this directory to a T4 runtime. In the notebook, change to the uploaded directory and run the following cells. The scripts use Python 3.11 or newer and the runtime's CUDA-enabled PyTorch 2.6 or newer.

```python
%cd /content/c4_gui_grounding
!apt-get -qq update && apt-get -qq install -y fonts-noto-cjk
%pip install -q onnx onnxruntime Pillow numpy
!python train_and_export.py --output-dir results --workers 2
```

The default schedule uses 28 epochs, 50 optimizer steps per epoch, and 64 fresh frames per step. Before fitting, the script times a separate 80,000-frame CUDA synthesis run, including atlas construction and GPU synchronization. The cloud report records the measured throughput and elapsed time. To time only the compositor, run `python synth_train.py --benchmark-frames 80000 --batch-size 128`.

| Split | Seed | Renderer and use |
|---|---|---|
| Train | 20261240 | Multi-theme light, pastel, dark-mode and campaign Pillow artwork. CUDA combines page textures, premultiplied control sprites, translucent backdrops and posters, then applies a label-aligned viewport warp and quantization noise. |
| Dev | 61490281 | 800 separately drawn, encoded Pillow screenshots at 384 × 704, 384 × 736 or 384 × 816. Every epoch uses the same frames for checkpoint selection. The selected checkpoint's modal logit calibration is folded into its output convolution. |
| INT8 calibration | 37266109 | 256 fresh training-domain inputs for static activation ranges. The two final prediction convolutions retain floating-point precision. |
| Blind OOD | 94817263 | 4,200 independent dark and festival screenshots at 360 × 640, 360 × 780 or 360 × 840. Both frozen models receive identical image bytes and labels. |

The three renderers select CJK fonts independently. On Windows they use installed system fonts. On Linux they use Noto Sans CJK Regular for training, Noto Sans CJK Bold for dev and Noto Serif CJK for blind evaluation. Custom font files can be supplied through `C4_TRAIN_FONT`, `C4_DEV_FONT` and `C4_OOD_FONT`.

## Artifacts and metrics

The export produces single-file opset 17 models named `app_gui_grounding_v1_fp32.onnx` and `app_gui_grounding_v1_int8.onnx`. Their fixed input is `gui_input`, float32 RGB `[1,3,256,144]` scaled to `[0,1]`. Their output is `dets_map [1,8,32,18]`. Channels 0–3 contain class probabilities, 4–5 contain cell-relative center offsets, and 6–7 contain normalized width and height. The model has 132,680 trainable parameters. The training entry point checks stage shapes and the parameter budget at runtime.

`cloud_training_and_ood.json` records both SHA-256 digests and byte counts, the measured renderer speed, dev history, calibration settings, blind class counts, per-class AP and 100-frame cloud CPU timing. The training process first opens the blind renderer after both exports have passed interface checks and their digests have been recorded.

AP uses 101-point interpolated precision over the full confidence ranking at IoU ≥ 0.50, with class-wise NMS and up to 100 detections per image. Both 0.55 and 0.82 operating points use the deployed top-12 limit. A modal hit requires the highest-confidence dismiss center to fall strictly inside the target. A modal-free page with any retained dismiss above the threshold contributes one false positive.

## Verify and benchmark on Windows

From this directory, the CPU verification command exercises the 12-frame oracle, perturbed detections, class-wise NMS, AP edge cases and temporary ONNX interface fixtures. The optional full sweep renders all 800 dev images and runs the paired FP32/QDQ evaluator over all 4,200 blind screenshots. It verifies native image sizes, decodability, foreground labels and sample quotas. The verification report identifies fixture measurements separately from trained-model results.

```powershell
$ortPython = 'python'
& $ortPython -m py_compile @(Get-ChildItem -File *.py | ForEach-Object FullName)
& $ortPython verify_local.py --full-ood --output-json results/local_verification.json
```

After copying the two trained ONNX files and their cloud report to `results`, run the deployment benchmark.

```powershell
& $ortPython local_benchmark.py --fp32 results/app_gui_grounding_v1_fp32.onnx --int8 results/app_gui_grounding_v1_int8.onnx --cloud-report results/cloud_training_and_ood.json
```

The benchmark verifies artifact identity, warms each candidate on 15 screenshots, and measures the same 100 distinct encoded screenshots with single-threaded sequential CPU ORT. Each latency sample includes Pillow decode, RGB conversion, bilinear resize, normalization, inference and NumPy decoding. Source image generation takes place outside the timer.

| Deployment measurement | Passing value |
|---|---|
| Model size | ≤ 3,500,000 bytes |
| Blind four-class mAP@0.5 | ≥ 0.88 |
| Modal point-in-box hit rate at 0.82 | ≥ 0.93 |
| Modal-free false positive rate at 0.82 | < 0.015 |
| Local end-to-end P99 | < 12.0 ms |

The passing candidate with the lowest measured P99 is copied atomically to `libs/ml_artifacts/app_gui_grounding_v1.onnx` under the repository root. Use `--deploy-to` to select a different destination and `--output-json` to override `results/local_benchmark.json`. An empty passing set yields a diagnostic report and exit status 1.

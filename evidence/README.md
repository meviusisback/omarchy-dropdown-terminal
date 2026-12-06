# Bar-margin before/after evidence

Captured on the owner's machine (Omarchy/Hyprland, 2560x1440 @ scale 1, transform 0, `[font] base-size = 14`).

The live bar is normally 30px, so the old hardcoded y=36 did not clip there. To reproduce the owner's report, `[bar] scale-with-font = false` and `[bar] size-horizontal = 60` were applied temporarily; `prefix-60-crop.png` is the pre-fix dropdown at y=36 under that 60px bar, and `fixed-60-crop.png` is the fixed dropdown at y=60. The temporary override was restored immediately afterwards.

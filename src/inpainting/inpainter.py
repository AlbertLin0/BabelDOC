"""图像背景擦除与修复执行器：支持本地 CPU LaMa ONNX、远程 LaMa/IOPaint、笔画级 OpenCV 羽化修复与 PIL 兜底。"""
from __future__ import annotations

import io
import threading
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
import requests
from PIL import Image

from src.config.settings import settings
from src.inpainting.mask_generator import MaskGenerator, build_region_stroke_mask, estimate_local_bg_color
from src.schemas.bbox import BBox
from src.utils.logger import logger

_LAMA_LOCK = threading.Lock()
_LAMA_SESSION = None
_LAMA_CHECKED_PATH: Optional[str] = None


def _get_lama_onnx_session(model_path: Optional[str] = None):
    """懒加载本地 CPU LaMa ONNX 模型（若权重文件存在）。"""
    global _LAMA_SESSION, _LAMA_CHECKED_PATH
    path_str = model_path or settings.LAMA_ONNX_MODEL_PATH
    if not path_str:
        return None
    if _LAMA_SESSION is not None and _LAMA_CHECKED_PATH == path_str:
        return _LAMA_SESSION
    p = Path(path_str)
    if not p.is_file():
        return None
    with _LAMA_LOCK:
        if _LAMA_SESSION is not None and _LAMA_CHECKED_PATH == path_str:
            return _LAMA_SESSION
        try:
            import onnxruntime as ort

            sess_opts = ort.SessionOptions()
            sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            _LAMA_SESSION = ort.InferenceSession(
                str(p), sess_options=sess_opts, providers=["CPUExecutionProvider"]
            )
            _LAMA_CHECKED_PATH = path_str
            logger.info("已加载本地 CPU LaMa ONNX 修复模型: %s", p)
            return _LAMA_SESSION
        except Exception as e:
            logger.warning("加载本地 LaMa ONNX 模型失败 (%s)，自动降级", e)
            return None


class Inpainter:
    """
    分场景混合背景修复管理器（纯 CPU 友好）：
    1. 本地 LaMa ONNX（局部裁剪 512x512 推理 + 掩膜羽化贴回）
    2. 远程 LaMa / IOPaint HTTP 服务
    3. OpenCV 笔画级 Telea + 边缘羽化融合（纯 CPU < 50ms/页，无矩形补丁感）
    4. 零依赖 PIL 局部贴片兜底
    """

    def __init__(
        self,
        method: Optional[str] = None,
        lama_url: Optional[str] = "http://127.0.0.1:18001/api/v1/inpaint",
        lama_onnx_path: Optional[str] = None,
        dilation_px: Optional[int] = None,
        preserve_tables: Optional[bool] = None,
        preserve_stamps: Optional[bool] = None,
    ):
        self.method = (method or settings.INPAINT_METHOD).lower()
        self.lama_url = lama_url or settings.LAMA_API_URL
        self.lama_onnx_path = lama_onnx_path or settings.LAMA_ONNX_MODEL_PATH
        self.mask_generator = MaskGenerator(
            dilation_px=dilation_px,
            preserve_tables=preserve_tables,
            preserve_stamps=preserve_stamps,
        )

    def inpaint(
        self,
        image: Image.Image,
        bboxes: List[BBox],
        mask: Optional[Image.Image] = None,
    ) -> Image.Image:
        """对整张图像中指定的所有 BBox 区域进行文字无痕擦除，返回干净底图。"""
        if not bboxes and mask is None:
            return image.copy()

        if mask is None:
            mask = self.mask_generator.generate_mask(image, bboxes, stroke_level=True)

        mask_arr = np.array(mask.convert("L"))
        if not np.any(mask_arr > 0):
            return image.copy()

        method = self.method

        # 1. 本地 CPU LaMa ONNX（局部裁剪推理，兼顾速度与原图分辨率）
        if method in ("lama_onnx", "auto"):
            session = _get_lama_onnx_session(self.lama_onnx_path)
            if session is not None:
                try:
                    return self._inpaint_with_lama_onnx(image, mask_arr, bboxes, session)
                except Exception as e:
                    logger.warning("本地 LaMa ONNX 擦除失败: %s，降级至备用方案", e)

        # 2. 远程 LaMa / IOPaint REST 接口
        if method in ("lama", "auto") and self.lama_url:
            try:
                return self._inpaint_with_lama_api(image, mask)
            except Exception as e:
                logger.warning("远程 LaMa 服务擦除失败: %s，降级至备用方案", e)

        # 3. OpenCV 笔画级 Telea + 羽化融合
        if method in ("opencv", "auto", "lama_onnx", "lama"):
            try:
                return self._inpaint_with_opencv_feathered(image, mask_arr)
            except ImportError:
                logger.warning("OpenCV 未安装，降级至 PIL 贴片修复")

        # 4. 零依赖 PIL 局部邻域贴片兜底
        return self._inpaint_with_pil_patches(image, bboxes)

    @staticmethod
    def _sample_clean_border_bg(
        ctx_rgb: np.ndarray,
        inner_slice: Tuple[int, int, int, int],
    ) -> Tuple[np.ndarray, float]:
        """
        仅从文本框外圈（box 之外的 ctx 边缘）采样纯净背景色与纹理标准差，
        自动剔除可能紧贴框边的邻近文字或表格线像素，避免污染背景色估计。
        """
        iy0, iy1, ix0, ix1 = inner_slice
        h, w = ctx_rgb.shape[:2]
        ring_mask = np.ones((h, w), dtype=bool)
        ring_mask[iy0:iy1, ix0:ix1] = False
        ring_pixels = ctx_rgb[ring_mask]
        if len(ring_pixels) < 12:
            ring_pixels = ctx_rgb.reshape(-1, 3)

        # 用色度+亮度聚类：以中位数附近 70% 最集中的像素作为背景（兼容白底黑字与蓝底白字）
        med = np.median(ring_pixels, axis=0)
        dists = np.linalg.norm(ring_pixels.astype(np.float32) - med.astype(np.float32), axis=1)
        cutoff = np.percentile(dists, 70)
        clean = ring_pixels[dists <= max(cutoff, 8.0)]
        if len(clean) < 4:
            clean = ring_pixels
        bg_color = np.median(clean, axis=0)
        # 浅色纸张（亮度 > 205）取偏亮 75 分位纸色，避免邻近字迹暗像素把背景色拉灰导致浅灰框边
        bg_luma = float(0.299 * bg_color[0] + 0.587 * bg_color[1] + 0.114 * bg_color[2])
        if bg_luma > 205.0:
            bg_color = np.percentile(clean, 75, axis=0)
        bg_std = float(np.mean(np.std(clean.astype(np.float32), axis=0)))
        return bg_color, bg_std

    def clean_crop(
        self,
        original: Image.Image,
        box: Tuple[int, int, int, int],
        extra_pad: int = 12,
    ) -> Tuple[Image.Image, np.ndarray, np.ndarray]:
        """
        彻底无黑边擦除：
        - 均匀/浅渐变纸张（border_std <= 14，覆盖 95%+ 票据/合同）：整块实心覆盖为局部纯净底色
          （扣除表格线与红色公章），0 黑边、0 鬼影、0 膨胀腐蚀残留；
        - 复杂底纹/水印背景（border_std > 14）：用实心框 Mask 调用本地 LaMa ONNX（无边缘原字混回）
          补全背景纹理。
        注：返回的 stroke_mask 仅用于后续原字色/对齐方式提取，不再用于空心擦除。
        """
        w, h = original.size
        x0, y0, x1, y1 = map(int, box)
        px0, py0 = max(0, x0 - extra_pad), max(0, y0 - extra_pad)
        px1, py1 = min(w, x1 + extra_pad), min(h, y1 + extra_pad)

        ctx_rgb = np.array(original.crop((px0, py0, px1, py1)).convert("RGB"))
        iy0, iy1 = y0 - py0, y1 - py0
        ix0, ix1 = x0 - px0, x1 - px0
        inner_rgb = ctx_rgb[iy0:iy1, ix0:ix1]
        bg_color, bg_std = self._sample_clean_border_bg(ctx_rgb, (iy0, iy1, ix0, ix1))

        try:
            import cv2

            # 1. 仅用于风格测量（提取原字色、推断对齐）的笔画掩膜
            inner_stroke, _ = build_region_stroke_mask(
                inner_rgb,
                dilation_px=2,
                bg_color=bg_color,
            )

            # 2. 构造整块实心擦除掩膜（彻底消除空心笔画 Mask 导致的抗锯齿黑边与鬼影）
            solid_mask = np.full(inner_rgb.shape[:2], 255, dtype=np.uint8)

            # 仅扣除真正的红章与长表格线（不影响框内任何文字像素）
            if self.mask_generator.preserve_stamps:
                hsv = cv2.cvtColor(inner_rgb, cv2.COLOR_RGB2HSV)
                red1 = cv2.inRange(hsv, np.array([0, 55, 50]), np.array([12, 255, 255]))
                red2 = cv2.inRange(hsv, np.array([168, 55, 50]), np.array([180, 255, 255]))
                red_mask = cv2.dilate(cv2.bitwise_or(red1, red2), np.ones((3, 3), np.uint8))
                solid_mask = cv2.subtract(solid_mask, red_mask)

            if self.mask_generator.preserve_tables:
                # 关键修复：必须在带上下文外扩的 ctx_rgb 上检测真正贯穿框外的长表格线！
                # 绝不能在单行 inner_rgb 上用 20px 竖核做开运算，否则会把拉丁字母竖笔画 (l/I/d/h/t/M) 误判成竖线留下黑条！
                ch, cw = ctx_rgb.shape[:2]
                ih, iw = inner_rgb.shape[:2]
                gray_ctx = cv2.cvtColor(ctx_rgb, cv2.COLOR_RGB2GRAY)
                bg_luma = float(0.299 * bg_color[0] + 0.587 * bg_color[1] + 0.114 * bg_color[2])
                if bg_luma >= 128.0:
                    dark_ctx = (gray_ctx < bg_luma - 35).astype(np.uint8) * 255
                else:
                    dark_ctx = (gray_ctx > bg_luma + 35).astype(np.uint8) * 255

                # 竖表格线必须明显长于文字行高并贯穿上下外扩区（>= ih + 14 且 >= 0.85 * ch）
                v_len = max(ih + 14, int(ch * 0.85))
                if ch >= v_len and v_len >= 28:
                    v_ctx = cv2.morphologyEx(dark_ctx, cv2.MORPH_OPEN, np.ones((v_len, 1), np.uint8))
                else:
                    v_ctx = np.zeros_like(dark_ctx)

                # 横表格线必须明显宽于局部字宽并贯穿左右外扩区（>= iw + 14 且 >= 0.85 * cw）
                h_len = max(iw + 14, int(cw * 0.85))
                if cw >= h_len and h_len >= 40:
                    h_ctx = cv2.morphologyEx(dark_ctx, cv2.MORPH_OPEN, np.ones((1, h_len), np.uint8))
                else:
                    h_ctx = np.zeros_like(dark_ctx)

                rules_inner = cv2.bitwise_or(h_ctx, v_ctx)[iy0:iy1, ix0:ix1]
                solid_mask = cv2.subtract(solid_mask, rules_inner)

            # 3. 分场景擦除：
            #    场景 A：纯色/均匀纸张 -> 直接用局部纯净纸色整块覆盖（100% 无黑边，零色差）
            if bg_std <= 14.0:
                cleaned_inner = inner_rgb.copy()
                cleaned_inner[solid_mask > 0] = np.clip(np.round(bg_color), 0, 255).astype(np.uint8)
                return Image.fromarray(cleaned_inner), inner_stroke, bg_color

            #    场景 B：复杂纹理/渐变/底纹 -> 用实心框 Mask 走本地 LaMa ONNX（或实心框 Telea 兜底）
            ctx_mask = np.zeros(ctx_rgb.shape[:2], dtype=np.uint8)
            ctx_mask[iy0:iy1, ix0:ix1] = solid_mask
            session = _get_lama_onnx_session(self.lama_onnx_path) if self.method in ("auto", "lama_onnx") else None
            if session is not None:
                repaired_ctx = self._run_lama_onnx_patch(ctx_rgb, ctx_mask, session)
            else:
                repaired_ctx = self._telea_feathered_rgb(ctx_rgb, ctx_mask)

            cleaned_inner = repaired_ctx[iy0:iy1, ix0:ix1]
            return Image.fromarray(cleaned_inner), inner_stroke, bg_color
        except ImportError:
            crop = original.crop((x0, y0, x1, y1)).convert("RGB")
            fill = tuple(int(c) for c in bg_color)
            return Image.new("RGB", crop.size, fill), np.full((y1 - y0, x1 - x0), 255, np.uint8), bg_color

    def _run_lama_onnx_patch(self, rgb: np.ndarray, mask: np.ndarray, session) -> np.ndarray:
        """对单个 RGB+Mask 局部块运行 LaMa ONNX 推理（自动适配模型输入分辨率 512/800 等），硬替换掩膜区避免原黑字回渗。"""
        import cv2

        orig_h, orig_w = rgb.shape[:2]
        inputs = session.get_inputs()
        in_shape = inputs[0].shape
        target_h = int(in_shape[2]) if len(in_shape) >= 4 and isinstance(in_shape[2], int) and in_shape[2] > 0 else 512
        target_w = int(in_shape[3]) if len(in_shape) >= 4 and isinstance(in_shape[3], int) and in_shape[3] > 0 else 512

        img_resized = cv2.resize(rgb, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
        mask_resized = cv2.resize(mask, (target_w, target_h), interpolation=cv2.INTER_NEAREST)

        img_tensor = np.transpose(img_resized.astype(np.float32) / 255.0, (2, 0, 1))[None, ...]
        mask_tensor = (mask_resized > 127).astype(np.float32)[None, None, ...]

        out = session.run(None, {inputs[0].name: img_tensor, inputs[1].name: mask_tensor})[0]
        pred = np.transpose(out[0], (1, 2, 0))
        if pred.max() <= 1.5:
            pred = pred * 255.0
        pred_u8 = np.clip(pred, 0, 255).astype(np.uint8)
        pred_resized = cv2.resize(pred_u8, (orig_w, orig_h), interpolation=cv2.INTER_LINEAR)

        # 直接在掩膜内用 LaMa 输出替换（不再对掩膜边界做高斯混合，彻底杜绝原文字黑边回渗）
        result = rgb.copy()
        result[mask > 0] = pred_resized[mask > 0]
        return result

    def _inpaint_with_lama_onnx(
        self,
        image: Image.Image,
        mask_arr: np.ndarray,
        bboxes: List[BBox],
        session,
    ) -> Image.Image:
        """按连通区域裁剪运行 LaMa ONNX，纯 CPU 下速度与细节双优。"""
        import cv2

        result = np.array(image.convert("RGB"))
        h, w = result.shape[:2]
        # 按掩膜膨胀后合并临近区域，减少推理次数
        grouped = cv2.dilate(mask_arr, np.ones((25, 25), np.uint8), iterations=1)
        num_labels, _, stats, _ = cv2.connectedComponentsWithStats(grouped)
        pad = 24
        for idx in range(1, num_labels):
            x, y, bw, bh, _ = stats[idx]
            x0, y0 = max(0, x - pad), max(0, y - pad)
            x1, y1 = min(w, x + bw + pad), min(h, y + bh + pad)
            sub_mask = mask_arr[y0:y1, x0:x1]
            if not np.any(sub_mask > 0):
                continue
            result[y0:y1, x0:x1] = self._run_lama_onnx_patch(result[y0:y1, x0:x1], sub_mask, session)
        return Image.fromarray(result)

    def _inpaint_with_lama_api(self, image: Image.Image, mask: Image.Image) -> Image.Image:
        img_buf = io.BytesIO()
        image.save(img_buf, format="PNG")
        mask_buf = io.BytesIO()
        mask.save(mask_buf, format="PNG")

        files = {
            "image": ("image.png", img_buf.getvalue(), "image/png"),
            "mask": ("mask.png", mask_buf.getvalue(), "image/png"),
        }
        resp = requests.post(self.lama_url, files=files, timeout=30)
        if resp.status_code == 200:
            return Image.open(io.BytesIO(resp.content)).convert("RGB")
        raise RuntimeError(f"LaMa 接口响应状态码: {resp.status_code}")

    @staticmethod
    def _telea_feathered_rgb(rgb: np.ndarray, mask: np.ndarray) -> np.ndarray:
        """OpenCV Telea 修复（仅替换掩膜内像素，不做外扩原字混合，彻底避免黑边残留）。"""
        import cv2

        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        repaired_bgr = cv2.inpaint(bgr, mask, inpaintRadius=4, flags=cv2.INPAINT_TELEA)
        repaired_rgb = cv2.cvtColor(repaired_bgr, cv2.COLOR_BGR2RGB)
        result = rgb.copy()
        result[mask > 0] = repaired_rgb[mask > 0]
        return result

    def _inpaint_with_opencv_feathered(self, image: Image.Image, mask_arr: np.ndarray) -> Image.Image:
        rgb = np.array(image.convert("RGB"))
        out = self._telea_feathered_rgb(rgb, mask_arr)
        return Image.fromarray(out)

    def _inpaint_with_pil_patches(self, image: Image.Image, bboxes: List[BBox]) -> Image.Image:
        result = image.copy()
        w, h = image.size
        for box in bboxes:
            dilated = box.dilate(3, max_w=w, max_h=h)
            x0, y0, x1, y1 = dilated.as_int_tuple()
            if x1 <= x0 or y1 <= y0:
                continue
            sample_pixels = []
            if y0 > 2:
                sample_pixels.extend(image.crop((x0, y0 - 2, x1, y0)).getdata())
            if y1 < h - 2:
                sample_pixels.extend(image.crop((x0, y1, x1, y1 + 2)).getdata())
            if x0 > 2:
                sample_pixels.extend(image.crop((x0 - 2, y0, x0, y1)).getdata())
            if x1 < w - 2:
                sample_pixels.extend(image.crop((x1, y0, x1 + 2, y1)).getdata())

            if sample_pixels:
                bg_candidates = [p for p in sample_pixels if (p[0] + p[1] + p[2]) / 3.0 > 100] or sample_pixels
                fill_color = (
                    int(sum(p[0] for p in bg_candidates) / len(bg_candidates)),
                    int(sum(p[1] for p in bg_candidates) / len(bg_candidates)),
                    int(sum(p[2] for p in bg_candidates) / len(bg_candidates)),
                )
            else:
                fill_color = (255, 255, 255)
            result.paste(Image.new("RGB", (x1 - x0, y1 - y0), fill_color), (x0, y0))
        return result

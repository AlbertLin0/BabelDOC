import asyncio
import importlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import patch


def test_scanned_translation_uses_reconstruction_pipeline(tmp_path):
    translation_service = _load_translation_service()

    calls = {}

    class FakePipeline:
        def process(self, **kwargs):
            calls.update(kwargs)
            return types.SimpleNamespace(output_path=kwargs["output_path"])

    fake_orchestrator = types.ModuleType("src.pipeline.orchestrator")
    fake_orchestrator.TranslationReconstructPipeline = FakePipeline
    with patch.dict(sys.modules, {"src.pipeline.orchestrator": fake_orchestrator}):
        output_path = translation_service._translate_scanned_file(
            "input.pdf", tmp_path, "zh", "en"
        )

    assert output_path == tmp_path / "scanned_translated.pdf"
    assert calls == {
        "input_file": "input.pdf",
        "output_path": tmp_path / "scanned_translated.pdf",
        "target_lang": "zh",
        "source_lang": "en",
        "debug": False,
    }


def test_scanned_event_returns_reconstruction_output_for_both_results(tmp_path):
    translation_service = _load_translation_service()
    manager = _translation_manager(translation_service)
    input_path = tmp_path / "input.pdf"
    input_path.touch()
    output_path = tmp_path / "scanned_translated.pdf"
    output_path.touch()
    translation_service.config = SimpleNamespace(
        output_dir=tmp_path,
        debug=False,
        lang_in="en",
        lang_out="zh",
        qps=1,
    )

    async def events(_cfg):
        yield {"type": "detected Scanned File", "input_file": str(input_path)}

    with (
        patch.object(translation_service, "TranslationConfig", return_value=object()),
        patch.object(translation_service, "babeldoc_async_translate", events),
        patch.object(
            translation_service, "_translate_scanned_file", return_value=output_path
        ) as scanned_translation,
    ):
        mono_output, dual_output = asyncio.run(
            manager._run_translation(input_path, "task-1", lang_out="ja")
        )

    assert mono_output == output_path
    assert dual_output == output_path
    scanned_translation.assert_called_once_with(
        str(input_path), tmp_path / "task-1", "ja", "en"
    )


def test_finish_event_keeps_babeldoc_outputs(tmp_path):
    translation_service = _load_translation_service()
    manager = _translation_manager(translation_service)
    input_path = tmp_path / "input.pdf"
    input_path.touch()
    mono_path = tmp_path / "mono.pdf"
    dual_path = tmp_path / "dual.pdf"
    mono_path.touch()
    dual_path.touch()
    translation_service.config = SimpleNamespace(
        output_dir=tmp_path,
        debug=False,
        lang_in="en",
        lang_out="zh",
        qps=1,
    )

    async def events(_cfg):
        yield {
            "type": "finish",
            "translate_result": SimpleNamespace(
                mono_pdf_path=str(mono_path), dual_pdf_path=str(dual_path)
            ),
        }

    with (
        patch.object(translation_service, "TranslationConfig", return_value=object()),
        patch.object(translation_service, "babeldoc_async_translate", events),
        patch.object(translation_service, "_translate_scanned_file") as scanned_translation,
    ):
        mono_output, dual_output = asyncio.run(
            manager._run_translation(input_path, "task-2", lang_out="ja")
        )

    assert mono_output == mono_path
    assert dual_output == dual_path
    scanned_translation.assert_not_called()


def _translation_manager(translation_service):
    manager = object.__new__(translation_service.TranslationManager)
    manager.translator = object()
    manager.glossaries_by_target_language = {}
    return manager


def _load_translation_service():
    from babeldoc.docvision.doclayout import DocLayoutModel

    with patch.object(DocLayoutModel, "load_onnx", return_value=None):
        return importlib.import_module("babeldoc.services.translation_service")

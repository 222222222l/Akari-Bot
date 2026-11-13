import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import akari_image_models as models
import akari_moss_prompt as moss


class MossPromptTests(unittest.TestCase):
    def refine(self, draft, ratio='1:1', finish='stop', size=None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            key = root / 'key'
            key.write_text('test')
            cfg = {'llm_base': 'https://example.invalid/v1', 'llm_key_file': str(key)}
            response = io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(draft)}, 'finish_reason': finish}]}).encode())
            logs = []
            with patch.object(moss, 'ROOT', root), patch.object(models.urllib.request, 'urlopen', return_value=response) as req:
                result = models.refine(cfg, logs.append, '原始要求', 'moss-image', 0, ratio=ratio, size=size)
            return result, json.loads(req.call_args.args[0].data), logs, list(root.rglob('prompt.txt')) != []
    def test_caption_uses_official_skill_and_compiler(self):
        result, body, logs, saved = self.refine({'caption': 'A cat beside a sign reading "你好！".'})
        self.assertEqual(result, 'A cat beside a sign reading "你好！".')
        self.assertIn('MOSS-Image Prompt Enhancer', body['messages'][0]['content'])
        self.assertIn('1024x1024', body['messages'][0]['content'])
        self.assertTrue(saved)
        self.assertIn('skill=moss-image-prompt-enhancer', logs[-1])

    def test_layout_is_compiled_with_matching_canvas_and_exact_text(self):
        width, height = moss.canvas({}, '16:9')
        draft = {'width': width, 'height': height, 'bbox_coord_space': 'abs', 'bbox_format': 'xyxy',
                 'summary': {'caption': 'A minimal poster.'}, 'items': [
                     {'label': 'text', 'caption': 'Black type.', 'text': '你好！\n世界', 'bbox': [0, 0, width, height]}]}
        result, body, logs, saved = self.refine(draft, '16:9')
        compiled = json.loads(result)
        self.assertEqual(compiled['bbox_coord_space'], 'abs_centralized')
        self.assertEqual(compiled['items'][0]['text'], '你好！\n世界')
        self.assertEqual(compiled['items'][0]['bbox'], [-height//2, -width//2, height//2, width//2])
        self.assertNotIn('width', compiled)
        self.assertTrue(saved)
        draft['width'] += 32
        self.assertEqual(self.refine(draft, '16:9')[0], '原始要求')

    def test_invalid_or_truncated_output_falls_back(self):
        for draft in ({'caption': ''}, {'caption': 'cat', 'extra': True}, ['cat']):
            self.assertEqual(self.refine(draft)[0], '原始要求')
        self.assertEqual(self.refine({'caption': 'cat'}, finish='length')[0], '原始要求')
        with patch.object(models.urllib.request, 'urlopen') as req:
            self.assertEqual(models.refine({'image_prompt_refine': False}, print, '猫', 'moss-image', 0), '猫')
            req.assert_not_called()

    def test_explicit_size_fixes_the_canvas(self):
        # 2560x1440 超过 MOSS 的 2MP 上限，先按模型上限收缩
        size = models.resolve_size({}, 'moss-image', '16:9', models.parse_size_token('2560x1440'))
        self.assertLessEqual(size['width'] * size['height'], 2.0 * 1024 * 1024)
        size = models.resolve_size({'moss_image_max_pixels': 4.2}, 'moss-image', '16:9', models.parse_size_token('2560x1440'))
        self.assertEqual((size['width'], size['height']), (2560, 1440))
        result, body, _logs, _saved = self.refine({'caption': 'A cat.'}, size=size)
        content = body['messages'][0]['content']
        self.assertIn('2560x1440, fixed by the size the user asked for', content)
        self.assertIn('2560x1440', content)
        self.assertEqual(result, 'A cat.')
        width, height = moss.canvas({}, '16:9', size)
        draft = {'width': width, 'height': height, 'bbox_coord_space': 'abs', 'bbox_format': 'xyxy',
                 'summary': {'caption': 'A poster.'}, 'items': [
                     {'label': 'text', 'caption': 'Black type.', 'text': '你好', 'bbox': [0, 0, width, height]}]}
        self.assertNotEqual(self.refine(draft, '16:9', size=size)[0], '原始要求')
        # 草稿用了比例自动算的画布 -> 不一致，回退原提示词
        self.assertEqual(self.refine(draft, '16:9')[0], '原始要求')

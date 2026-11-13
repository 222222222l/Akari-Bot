import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import akari_image as image
import akari_image_models as models
from PIL import Image


class ImageTests(unittest.TestCase):
    def test_explicit_user_choice_overrides_model_directive(self):
        result = models.parse_request({}, {'content': '用qwen image2.1画一只猫'}, '猫 | 16:9 | krea2')
        self.assertEqual(result[:3], ('猫', '16:9', 'qwen-image-2.1'))
        self.assertEqual(models.model_in('用KREA2生图'), 'krea2')

    def test_moss_routing_and_reference_rejection(self):
        for name in ('MOSS', 'moss image', 'MOSS-Image-Base', 'MOSS-Image-SFT'):
            result = models.parse_request({}, {'content': '用' + name + '画猫'}, '猫 | 16:9 | krea2')
            self.assertEqual(result[:3], ('猫', '16:9', 'moss-image'))
        self.assertEqual(models.parse_request({}, {}, 'MOSS: 猫 | 3:4')[0], '猫')
        self.assertEqual(models.parse_request({'image_default_model': 'moss-image'}, {}, '猫')[2], 'moss-image')
        with self.assertRaisesRegex(ValueError, 'MOSS'):
            models.parse_request({}, {'attachments': [{'url': 'https://a'}]}, '猫 | moss-image')

    def test_moss_graph_preserves_official_sampling(self):
        wf, seed = image.build_workflow({'moss_image_model_path': '/local/model'}, '猫', image.norm_ratio('16:9'), seed=42, model='moss-image')
        self.assertEqual(wf['1']['inputs']['model_path'], '/local/model')
        self.assertEqual(wf['4']['inputs']['text'], '猫')
        self.assertEqual(seed, 42)
        sampler = wf['16']['inputs']
        self.assertEqual((sampler['steps'], sampler['cfg'], sampler['sampler_name'], sampler['scheduler']), (50, 3, 'euler', 'sgm_uniform'))
        self.assertEqual(wf['15']['inputs']['shift'], 5)
        self.assertEqual(wf['13']['inputs']['single_layers'], '22')
        self.assertAlmostEqual(wf['6']['inputs']['width'] / wf['6']['inputs']['height'], 16 / 9, delta=.06)
        with self.assertRaisesRegex(ValueError, 'MOSS'):
            image.build_workflow({}, '猫', '1:1', model='moss-image', references=['a.png'])

    def test_moss_request_uses_selected_model(self):
        ev = {'content': '用MOSS画猫', 'user_openid': 'moss-test'}
        with patch.object(image, 'generate', return_value=(b'png', 42)) as generate, patch.object(image, 'send_image_bytes', return_value=True):
            self.assertTrue(image.request({'image_cooldown_secs': 0, 'image_prompt_refine': False}, lambda s: None, ev, '猫 | 16:9 | krea2', lambda: 'token')[0])
            self.assertEqual(generate.call_args.kwargs['model'], 'moss-image')
            self.assertEqual(generate.call_args.args[3], image.norm_ratio('16:9'))

    def test_legacy_ratio_and_default(self):
        self.assertEqual(models.parse_request({}, {}, '猫 | 横屏')[:3], ('猫', '横屏', 'krea2'))
        self.assertEqual(models.parse_request({'image_default_model': 'qwen-image-2.1'}, {}, '猫')[2], 'qwen-image-2.1')

    def test_edit_limits_and_explicit_krea_rejection(self):
        refs = [{'url': 'https://example.invalid/image.png'}] * 3
        self.assertEqual(models.parse_request({}, {'attachments': refs}, '换背景')[2], 'qwen-image-2.1')
        with self.assertRaisesRegex(ValueError, '三张'):
            models.parse_request({}, {'attachments': refs * 2}, '换背景')
        with self.assertRaisesRegex(ValueError, 'Krea2'):
            models.parse_request({}, {'attachments': refs}, '换背景 | krea2')

    def test_official_t2i_parameters_and_aspect_ratio(self):
        wf, seed = image.build_workflow({}, '测试', image.norm_ratio('16:9'), seed=42, model='qwen-image-2.1')
        self.assertEqual(seed, 42)
        self.assertEqual(wf['452']['inputs']['prompt'], '测试')
        sampler = wf['458']['inputs']
        self.assertEqual((sampler['steps'], sampler['cfg'], sampler['sampler_name'], sampler['scheduler']), (25, 1, 'euler', 'simple'))
        size = wf['456']['inputs']
        self.assertAlmostEqual(size['width'] / size['height'], 16 / 9, delta=.06)

    def test_three_refs_order_and_edit_canvas(self):
        wf, _ = image.build_workflow({}, '编辑', '1:1', seed=5, model='qwen-image-2.1', references=['a.png', 'b.png', 'c.png'])
        for i, name in enumerate(['a.png', 'b.png', 'c.png'], 1):
            self.assertEqual(wf['reference_' + str(i)]['inputs']['image'], name)
            self.assertEqual(wf['474']['inputs']['images.image_' + str(i)], ['reference_' + str(i), 0])
        self.assertFalse(wf['468']['inputs']['switch'])
        self.assertEqual(wf['468']['inputs']['on_false'], ['474', 2])
        self.assertEqual(wf['474']['inputs']['vae'], ['454', 0])

    def test_refine_default_model_and_fallback(self):
        cfg = {'llm_base': 'https://example.invalid/v1', 'llm_key_file': 'unused'}
        reply = io.BytesIO(json.dumps({'choices': [{'message': {'content': '润色后的猫'}}]}).encode())
        with patch.object(Path, 'read_text', return_value='test-key'), patch.object(models.urllib.request, 'urlopen', return_value=reply) as req:
            self.assertEqual(models.refine(cfg, lambda s: None, '猫', 'krea2', 0), '润色后的猫')
            body = json.loads(req.call_args.args[0].data)
            self.assertEqual(body['model'], 'Qwen3.8-27B')
            self.assertEqual(req.call_args.args[0].full_url, 'https://example.invalid/v1/chat/completions')
        self.assertEqual(models.refine({}, lambda s: None, '猫', 'krea2', 0), '猫')
        self.assertEqual(models.refine({'image_prompt_refine': False}, lambda s: None, '猫', 'krea2', 0), '猫')

    def test_upload_limits_and_order(self):
        uploaded = []
        def png(color):
            b = io.BytesIO()
            Image.new('RGB', (20, 10), color).save(b, format='PNG')
            return b.getvalue()
        def req(url, data=None, *args, **kwargs):
            if data is None:
                return io.BytesIO(png({'https://a': 'red', 'https://b': 'green', 'https://c': 'blue'}[url]))
            uploaded.append(data)
            return io.BytesIO(json.dumps({'name': str(len(uploaded))+'.png', 'subfolder': 'refs'}).encode())
        names = models.upload_references({}, [{'url': 'https://a'}, {'url': 'https://b'}, {'url': 'https://c'}], req)
        self.assertEqual(names, ['refs/1.png', 'refs/2.png', 'refs/3.png'])
        self.assertIn(png('red'), uploaded[0])
        with self.assertRaisesRegex(ValueError, '大小'):
            models.upload_references({'image_reference_max_bytes': 2}, [{'url': 'https://a'}], req)

    def test_reference_pixel_cap_and_small_image_preserved(self):
        for size in [(2400, 1600), (400, 200), (1000, 1000)]:
            b = io.BytesIO()
            Image.new('RGBA', size, (255, 0, 0, 128)).save(b, format='PNG')
            with Image.open(io.BytesIO(models.normalize_reference(b.getvalue()))) as result:
                self.assertLessEqual(result.width * result.height, 1_000_000)
                self.assertAlmostEqual(result.width / result.height, size[0] / size[1], delta=.005)
                self.assertEqual(result.getpixel((0, 0))[3], 128)
                if size[0] * size[1] <= 1_000_000:
                    self.assertEqual(result.size, size)

    def test_animated_formats_only_keep_first_frame(self):
        for fmt in ('GIF', 'PNG', 'WEBP'):
            with self.subTest(format=fmt):
                b = io.BytesIO()
                Image.new('RGB', (32, 32), 'red').save(b, format=fmt, save_all=True,
                    append_images=[Image.new('RGB', (32, 32), 'blue')], duration=100, loop=0, lossless=True)
                with Image.open(io.BytesIO(models.normalize_reference(b.getvalue()))) as result:
                    self.assertEqual(result.n_frames, 1)
                    self.assertEqual(result.convert('RGB').getpixel((0, 0)), (255, 0, 0))

    def test_request_wires_edit_and_refinement(self):
        ev = {'content': '用qwenimage2.1改图', 'user_openid': 'image-test', 'attachments': [{'url': 'https://a'}]}
        with patch.object(models, 'upload_references', return_value=['a.png']), patch.object(models, 'refine', return_value='已润色') as refine, patch.object(image, 'generate', return_value=(b'png', 5)) as generate, patch.object(image, 'send_image_bytes', return_value=True):
            self.assertTrue(image.request({'image_cooldown_secs': 0}, lambda s: None, ev, '修改背景', lambda: 'token')[0])
            self.assertEqual(refine.call_args.args[-1], 1)
            self.assertEqual(generate.call_args.args[2], '已润色')
            self.assertEqual(generate.call_args.kwargs['references'], ['a.png'])
            self.assertEqual(generate.call_args.kwargs['model'], 'qwen-image-2.1')


class SizeParameterTests(unittest.TestCase):
    def png(self, width, height, noise=False):
        frame = (Image.frombytes('RGB', (width, height), os.urandom(width * height * 3)) if noise
                 else Image.new('RGB', (width, height), 'navy'))
        out = io.BytesIO()
        frame.save(out, format='PNG')
        return out.getvalue()

    def test_size_parameters_from_spec_and_content(self):
        self.assertEqual(models.parse_request({}, {}, '猫 | 16:9 | 1024x1536 | krea2')[4],
                         {'kind': 'pixels', 'width': 1024, 'height': 1536, 'source': '1024x1536'})
        # 比例、尺寸、模型顺序随意
        self.assertEqual(models.parse_request({}, {}, '猫 | 2m | 3:4 | moss-image')[:3], ('猫', '3:4', 'moss-image'))
        # 具体像素不能被当成比例
        result = models.parse_request({}, {}, '猫 | 1920x1080')
        self.assertEqual((result[1], result[4]['kind'], result[4]['width']), ('1:1', 'pixels', 1920))
        for token, kind in (('1080p', 'short_side'), ('尺寸：2m', 'megapixels'), ('2k', 'long_side'), ('高清', 'short_side')):
            self.assertEqual(models.parse_size_token(token)['kind'], kind)
            self.assertEqual(models.parse_request({}, {}, '猫 | ' + token)[4]['kind'], kind)
        # “200万像素”是 2MP，不是 200MP
        self.assertEqual(models.parse_size_token('200万像素'), {'kind': 'megapixels', 'value': 2.0, 'source': '200万像素'})
        self.assertEqual(models.parse_size_token('480p'), {'kind': 'short_side', 'value': 480, 'source': '480p'})
        # 指令里漏了尺寸，用用户原文补上
        self.assertEqual(models.parse_request({}, {'content': '出图 1080p 就行'}, '猫 | 16:9')[4]['kind'], 'short_side')
        self.assertEqual(models.parse_request({}, {'content': '要4k的'}, '猫 | krea2')[4]['kind'], 'long_side')
        # 小数是比例，不是尺寸
        self.assertIsNone(models.parse_request({}, {'content': '画个16x9的'}, '猫 | 16:9')[4])

    def test_resolve_size_snaps_clamps_and_honours_model_caps(self):
        wide = image.norm_ratio('16:9')
        got = models.resolve_size({}, 'krea2', wide, models.parse_size_token('1920x1080'))
        self.assertEqual((got['width'], got['height'], got['label']), (1920, 1088, '1920x1088'))
        self.assertTrue(got['resizable'])
        self.assertEqual(got['requested'], {'width': 1920, 'height': 1080})
        self.assertTrue(models.resolve_size({}, 'krea2', wide, models.parse_size_token('1024x1536'))['exact'])
        over = models.resolve_size({}, 'krea2', wide, models.parse_size_token('4000x4000'))
        self.assertLessEqual(over['width'] * over['height'], 4.2 * 1024 * 1024)
        self.assertFalse(over['resizable'])
        moss = models.resolve_size({}, 'moss-image', '1:1', models.parse_size_token('2048x2048'))
        self.assertLessEqual(moss['width'] * moss['height'], 2.0 * 1024 * 1024)
        raised = models.resolve_size({'moss_image_max_pixels': 4.2}, 'moss-image', '1:1', models.parse_size_token('2048x2048'))
        self.assertEqual((raised['width'], raised['height']), (2048, 2048))
        tier = models.resolve_size({}, 'krea2', wide, models.parse_size_token('1080p'))
        self.assertAlmostEqual(tier['width'] / tier['height'], 16 / 9, delta=.02)
        self.assertEqual(tier['width'] % 16, 0)
        self.assertIsNone(models.resolve_size({}, 'krea2', wide, None))
        self.assertIsNone(models.resolve_size({'image_size_enabled': False}, 'krea2', '1:1', models.parse_size_token('2048x2048')))

    def test_explicit_size_sets_every_graph_canvas(self):
        wide = image.norm_ratio('16:9')
        size = models.resolve_size({}, 'krea2', wide, models.parse_size_token('1920x1080'))
        wf, _ = image.build_workflow({}, '测试', wide, seed=42, size=size)
        self.assertEqual((wf['52']['inputs']['width'], wf['52']['inputs']['height']), (1920, 1088))
        # ResolutionSelector 只认固定比例枚举，没接线就保持原样
        self.assertEqual(wf['49']['inputs']['aspect_ratio'], '16:9 (Widescreen)')
        # 传未解析的参数也认
        wf, _ = image.build_workflow({}, '测试', '1:1', seed=1, size=models.parse_size_token('1024x1024'))
        self.assertEqual((wf['52']['inputs']['width'], wf['52']['inputs']['height']), (1024, 1024))
        size = models.resolve_size({}, 'qwen-image-2.1', wide, models.parse_size_token('1920x1080'))
        wf, _ = image.build_workflow({}, '测试', wide, seed=42, model='qwen-image-2.1', size=size)
        self.assertEqual((wf['456']['inputs']['width'], wf['456']['inputs']['height']), (1920, 1088))
        wf, _ = image.build_workflow({}, '测试', wide, seed=42, model='moss-image',
                                     size=models.resolve_size({}, 'moss-image', wide, models.parse_size_token('2k')))
        self.assertEqual(wf['6']['inputs']['width'] % 16, 0)
        self.assertAlmostEqual(wf['6']['inputs']['width'] / wf['6']['inputs']['height'], 16 / 9, delta=.02)

    def test_request_passes_size_to_generate(self):
        ev = {'content': '画只猫 要1024x1536', 'user_openid': 'size-test'}
        with patch.object(image, 'generate', return_value=(b'png', 7)) as generate, patch.object(image, 'send_image_bytes', return_value=True):
            ok, info = image.request({'image_cooldown_secs': 0, 'image_prompt_refine': False}, lambda s: None, ev, '猫 | krea2', lambda: 'token')
        self.assertTrue(ok)
        self.assertEqual(generate.call_args.kwargs['size']['label'], '1024x1536')
        self.assertIn('size=1024x1536', info)

    def test_edit_mode_keeps_reference_canvas(self):
        ev = {'content': '改背景', 'user_openid': 'size-edit', 'attachments': [{'url': 'https://a'}]}
        with patch.object(models, 'upload_references', return_value=['a.png']), patch.object(image, 'generate', return_value=(b'png', 8)) as generate, patch.object(image, 'send_image_bytes', return_value=True):
            ok, info = image.request({'image_cooldown_secs': 0, 'image_prompt_refine': False}, lambda s: None, ev, '换背景 | 2048x2048', lambda: 'token')
        self.assertTrue(ok)
        self.assertIsNone(generate.call_args.kwargs['size'])
        self.assertNotIn('size=', info)

    def test_exact_pixels_restored_and_oversize_shrunk_for_upload(self):
        logs = []
        size = models.resolve_size({}, 'krea2', image.norm_ratio('16:9'), models.parse_size_token('1920x1080'))
        out = image._resize_to_request({}, logs.append, self.png(size['width'], size['height']), size)
        with Image.open(io.BytesIO(out)) as result:
            self.assertEqual(result.size, (1920, 1080))
        clamped = models.resolve_size({}, 'krea2', '1:1', models.parse_size_token('4000x4000'))
        data = self.png(clamped['width'], clamped['height'])
        self.assertIs(image._resize_to_request({}, logs.append, data, clamped), data)
        big = self.png(700, 700, noise=True)
        shrunk = image._fit_send_size({'image_max_send_bytes': 200_000}, logs.append, big)
        self.assertLess(len(shrunk), len(big))
        self.assertLessEqual(len(shrunk), 200_000)
        self.assertEqual(image._fit_send_size({'image_max_send_bytes': 200_000}, logs.append, b'x' * 10), b'x' * 10)


if __name__ == '__main__':
    unittest.main()

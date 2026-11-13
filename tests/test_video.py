import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import akari_video as video
from PIL import Image


def _png(color=(200, 60, 60), size=(64, 48)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='PNG')
    return buf.getvalue()


def _ev(n_att=2, content='图1和图2算首尾帧，做个动态图'):
    return {'type': 'GROUP_AT_MESSAGE_CREATE', 'scene': 'group',
            'group_openid': 'g1', 'msg_id': 'm1', 'content': content,
            'attachments': [{'url': 'https://example.invalid/%d.jpg' % i,
                             'url_type': 1} for i in range(1, n_att + 1)]}


class SpecTests(unittest.TestCase):
    def test_two_refs_mean_first_and_last_frame(self):
        for spec in ('@附件 @2 | 慢慢变大 | 4秒', '@1->@2 | 慢慢变大 | 4秒',
                     '图1和图2 | 慢慢变大', '第一张和第二张 | 慢慢变大'):
            sp = video.split_spec(spec, {})
            self.assertEqual((sp['ref'], sp['last_ref'], sp['flf']), ('@附件', '@2', True)
                             if spec.startswith('@附件') else (sp['ref'], sp['last_ref'], True),
                             spec)
            self.assertEqual(sp['motion'], '慢慢变大', spec)
            self.assertEqual(sp['frame_prompt'], '', spec)

    def test_single_frame_specs_keep_old_behaviour(self):
        sp = video.split_spec('@附件 | 她眨眼并挥手 | 3秒', {})
        self.assertEqual((sp['ref'], sp['last_ref'], sp['flf']), ('@附件', '', False))
        self.assertEqual((sp['motion'], sp['secs']), ('她眨眼并挥手', 3.0))
        sp = video.split_spec('樱花树下的少女回头微笑 | 她回头挥手 | 3:4 | 3秒', {})
        self.assertEqual((sp['ref'], sp['frame_prompt'], sp['ratio']),
                         ('', '樱花树下的少女回头微笑', '3:4'))

    def test_english_motion_words_are_not_image_refs(self):
        sp = video.split_spec('the subject turns her head, this image feels alive | 4秒', {})
        self.assertEqual((sp['ref'], sp['last_ref']), ('', ''))
        self.assertIn('turns her head', sp['frame_prompt'])

    def test_third_ref_does_not_swallow_motion_text(self):
        sp = video.split_spec('@1 -> @2 | 慢慢变成第二张 | 3秒', {})
        self.assertEqual((sp['ref'], sp['last_ref']), ('@1', '@2'))
        self.assertEqual(sp['motion'], '慢慢变成第二张')

    def test_wants_flf(self):
        self.assertTrue(video.wants_flf('图1和图2算首尾帧，做个大肥鱼睡醒的动态图'))
        self.assertTrue(video.wants_flf('make it a first-last frame video'))
        self.assertTrue(video.wants_flf('第一张和第二张接起来'))
        self.assertFalse(video.wants_flf('让这个表情包动起来'))
        self.assertFalse(video.wants_flf('10点和2点见，这张图真可爱'))


class WorkflowTests(unittest.TestCase):
    def test_first_last_frame_wiring(self):
        wf, seed, dur = video.build_workflow({}, 'f.png', 'walks forward', 4,
                                             seed=7, last_png_name='l.png')
        loads = video._find_all(wf, 'LoadImage')
        self.assertEqual(len(loads), 2)
        self.assertEqual([wf[n]['inputs']['image'] for n in loads], ['f.png', 'l.png'])
        tgt = video._find(wf, 'MiniMaxH3ImageToVideo')
        self.assertEqual(wf[tgt]['inputs']['first_frame'], [loads[0], 0])
        self.assertEqual(wf[tgt]['inputs']['last_frame'], [loads[1], 0])
        self.assertEqual(wf[tgt]['inputs']['prompt'], 'walks forward')
        self.assertEqual(wf[video._find(wf, 'RandomNoise')]['inputs']['noise_seed'], 7)
        self.assertEqual(dur, 4.0)

    def test_single_frame_leaves_last_frame_unset(self):
        wf, _, _ = video.build_workflow({}, 'f.png', 'm', 3)
        tgt = video._find(wf, 'MiniMaxH3ImageToVideo')
        self.assertEqual(len(video._find_all(wf, 'LoadImage')), 1)
        self.assertNotIn('last_frame', wf[tgt]['inputs'])

    def test_missing_flf_workflow_file_is_built_inline(self):
        cfg = {'video_flf_workflow': '/nonexistent/flf.json'}
        wf, _, _ = video.build_workflow(cfg, 'f.png', 'm', 3, last_png_name='l.png')
        loads = video._find_all(wf, 'LoadImage')
        tgt = video._find(wf, 'MiniMaxH3ImageToVideo')
        self.assertEqual(len(loads), 2)
        self.assertEqual(wf[tgt]['inputs']['last_frame'], [loads[1], 0])

    def test_flf_default_workflow_file_exists(self):
        self.assertTrue(os.path.isfile(video._FLF_WF_DEFAULT),
                        '首尾帧工作流文件缺失: ' + video._FLF_WF_DEFAULT)
        with open(video._FLF_WF_DEFAULT, encoding='utf-8') as f:
            wf = json.load(f)
        tgt = video._find(wf, 'MiniMaxH3ImageToVideo')
        self.assertEqual(len(video._find_all(wf, 'LoadImage')), 2)
        self.assertIsInstance(wf[tgt]['inputs']['last_frame'], list)

    def test_filename_refs_work_for_both_frames(self):
        sp = video.split_spec('@a.png -> @b.png | crossfade | 5秒', {})
        self.assertEqual((sp['ref'], sp['last_ref']), ('a.png', 'b.png'))

    def test_raw_both_adds_a_second_encoder_node(self):
        wf, _, _ = video.build_workflow({}, 'f.png', 'm', 3, raw_mode='both')
        nodes = [n for n in wf.values() if isinstance(n, dict)
                 and n.get('class_type') == 'VHS_VideoCombine']
        self.assertEqual(len(nodes), 2)
        self.assertEqual(sorted(n['inputs']['format'] for n in nodes),
                         ['image/gif', video.MP4_FORMAT])
        self.assertEqual(len(set(n['inputs']['filename_prefix'] for n in nodes)), 1,
                         '两个编码器写同一个前缀，只是后缀不同')
        # mp4 节点吃的是同一批帧
        gif = [n for n in nodes if n['inputs']['format'] == 'image/gif'][0]
        mp4 = [n for n in nodes if n['inputs']['format'] == video.MP4_FORMAT][0]
        self.assertEqual(gif['inputs']['images'], mp4['inputs']['images'])

    def test_raw_only_replaces_the_gif_encoder(self):
        wf, _, _ = video.build_workflow({}, 'f.png', 'm', 3, raw_mode='only')
        nodes = [n for n in wf.values() if isinstance(n, dict)
                 and n.get('class_type') == 'VHS_VideoCombine']
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]['inputs']['format'], video.MP4_FORMAT)
        self.assertEqual(nodes[0]['inputs']['pix_fmt'], 'yuv420p')

    def test_gif_only_by_default(self):
        wf, _, _ = video.build_workflow({}, 'f.png', 'm', 3)
        nodes = [n for n in wf.values() if isinstance(n, dict)
                 and n.get('class_type') == 'VHS_VideoCombine']
        self.assertEqual([n['inputs']['format'] for n in nodes], ['image/gif'])


class RefTests(unittest.TestCase):
    def test_norm_ref_aliases(self):
        for raw, want in (('@附件', '@附件'), ('@1', '@1'), ('附件2', '@2'), ('图2', '@2'),
                          ('第二张', '@2'), ('attach 3', '@3'), ('@图一', '@1'),
                          ('a.png', 'a.png'), ('/tmp/x.png', '/tmp/x.png'),
                          ('https://x/y.png', 'https://x/y.png'), ('', '')):
            self.assertEqual(video._norm_ref(raw), want, raw)

    def test_pick_frame_uses_second_attachment(self):
        seen = []

        def fake_download(url, token_get, cfg):
            seen.append(url)
            return _png()

        with patch.object(video, '_download', fake_download):
            png, src = video.pick_frame({}, lambda *a: None, _ev(), '@2', lambda: 't')
        self.assertEqual(src, 'attachment#2')
        self.assertEqual(len(seen), 1)
        self.assertEqual(png[:4], b'\x89PNG')

    def test_pick_frames_keeps_placeholders(self):
        with patch.object(video, '_download', lambda u, t, c: _png()):
            out = video.pick_frames({}, lambda *a: None, _ev(), ['@附件', ''], lambda: 't')
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1], (None, ''))
        self.assertEqual(out[0][1], 'attachment')


class RequestTests(unittest.TestCase):
    """request() 全链路（不碰 ComfyUI / 不发 QQ）。"""

    def _run(self, spec, ev, cfg=None, generate=None, logs=None):
        cfg = dict({'video_cooldown_secs': 0, 'video_wait_secs': 30,
                    'video_flf_fallback_i2v': True}, **(cfg or {}))
        logs = logs if logs is not None else []
        calls = []
        with tempfile.TemporaryDirectory() as d:
            cfg.setdefault('comfy_input_dir', d)
            cfg.setdefault('comfy_output_dir', d)
            cfg.setdefault('video_raw_dir', os.path.join(d, 'videos'))

            def fake_generate(c, log, name, motion, secs, timeout=None,
                              last_png_name=None, raw_mode=None):
                gif = b'GIF89a' + b'0' * 100
                return (None, 1234, b'ftypmp4fake') if raw_mode == 'only' \
                    else (gif, 1234, b'ftypmp4fake' if raw_mode else None)

            target = generate or fake_generate

            def recording(c, log, name, motion, secs, timeout=None,
                          last_png_name=None, raw_mode=None):
                calls.append({'first': name, 'last': last_png_name, 'motion': motion,
                              'raw_mode': raw_mode})
                self.assertTrue(os.path.isfile(os.path.join(d, name)))
                if last_png_name:
                    self.assertTrue(os.path.isfile(os.path.join(d, last_png_name)))
                return target(c, log, name, motion, secs, last_png_name=last_png_name,
                              raw_mode=raw_mode)

            def raw_sent(c, e, token, log, path, tag=''):
                calls.append({'raw': path})
                return True, ''

            with patch.object(video, '_download', lambda u, t, c: _png()), \
                    patch.object(video, 'generate', recording), \
                    patch.object(video, 'shrink_gif', lambda c, l, data: (data, 'note')), \
                    patch.object(video, 'send_gif', lambda *a, **k: True), \
                    patch.object(video, 'send_raw_file', raw_sent), \
                    patch.object(video, '_send_ts', {}):
                ok, info = video.request(cfg, (lambda *a: logs.append(a[0])), ev, spec,
                                         lambda: 'token')
            leftover = [n for n in os.listdir(d) if n.endswith('.png')]
            raw_dir = cfg['video_raw_dir']
            archived = [n for n in (os.listdir(raw_dir) if os.path.isdir(raw_dir) else [])
                        if n.endswith('.mp4')]
        return ok, info, calls, leftover, logs, archived

    def test_two_refs_render_first_last_frame(self):
        ev = _ev(2)
        ok, info, calls, leftover, _, _ = self._run('@附件 @2 | 睡醒又困呼呼 | 4秒', ev)
        self.assertTrue(ok, info)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(calls[0]['last'])
        self.assertNotEqual(calls[0]['first'], calls[0]['last'])
        self.assertEqual(leftover, [], '临时首尾帧要清掉')
        self.assertIn('attachment#2', info)

    def test_flf_is_auto_detected_when_model_omits_second_ref(self):
        ev = _ev(2, content='图1和图2算首尾帧，做个大肥鱼睡醒又困呼呼的动态图')
        ok, info, calls, _, logs, _ = self._run('@附件 | 睡醒又困呼呼 | 4秒', ev)
        self.assertTrue(ok, info)
        self.assertIsNotNone(calls[0]['last'], '没写 @2 也要用第二张当尾帧')
        self.assertIn('flf auto-detected', ' '.join(logs))

    def test_second_attachment_missing_falls_back_to_single_frame(self):
        ok, info, calls, _, logs, _ = self._run('@附件 @2 | 睡醒 | 3秒', _ev(1))
        self.assertTrue(ok, info)
        self.assertIsNone(calls[0]['last'])
        self.assertIn('flf skipped', ' '.join(logs))

    def test_flf_failure_retries_as_single_frame(self):
        seen = []

        def flf_fails(c, log, name, motion, secs, timeout=None, last_png_name=None,
                      raw_mode=None):
            seen.append(last_png_name)
            if last_png_name:
                raise RuntimeError('comfy error: last_frame unsupported')
            return b'GIF89a' + b'0' * 100, 99, None

        ok, info, _calls, leftover, logs, _ = self._run('@附件 @2 | 睡醒 | 3秒', _ev(2),
                                                        generate=flf_fails)
        self.assertTrue(ok, info)
        self.assertEqual(len(seen), 2, '先试首尾帧，失败再退单帧')
        self.assertIsNotNone(seen[0])
        self.assertIsNone(seen[1])
        self.assertIn('flf failed', ' '.join(logs))
        self.assertEqual(leftover, [])

    def test_model_chosen_single_attachment_is_respected(self):
        """模型指名只用 @2，就算对方提了首尾帧也不强加尾帧。"""
        ev = _ev(2, content='图1和图2算首尾帧')
        ok, info, calls, _, logs, _ = self._run('@2 | 动起来 | 3秒', ev)
        self.assertTrue(ok, info)
        self.assertIsNone(calls[0]['last'])
        self.assertNotIn('flf auto-detected', ' '.join(logs))

    def test_flf_can_be_disabled(self):
        ok, info, calls, _, _, _ = self._run('@附件 @2 | 睡醒 | 3秒', _ev(2),
                                             cfg={'video_flf_enabled': False})
        self.assertTrue(ok, info)
        self.assertIsNone(calls[0]['last'])

    def test_old_error_message_is_gone(self):
        logs = []
        ok, info, calls, _, _, _ = self._run('@附件 @2 | 大肥鱼睡醒又困呼呼 | 4秒', _ev(2),
                                             logs=logs)
        self.assertNotIn('no image matching', info)
        self.assertTrue(calls[0]['last'])

    def test_mp4_flag_sends_gif_and_original(self):
        ok, info, calls, _, logs, archived = self._run('@附件 | 让她动 | 3秒 | mp4', _ev(1))
        self.assertTrue(ok, info)
        self.assertEqual(calls[0]['raw_mode'], 'both')
        self.assertTrue(any('raw' in c for c in calls), '原片要跟着一起发')
        self.assertEqual(len(archived), 1)
        self.assertTrue(archived[0].endswith('.mp4'))
        self.assertIn('+rawok', info)

    def test_raw_only_skips_the_gif(self):
        ok, info, calls, _, _, archived = self._run('@附件 | 让她动 | 3秒 | 只要mp4', _ev(1))
        self.assertTrue(ok, info)
        self.assertEqual(calls[0]['raw_mode'], 'only')
        self.assertTrue(any('raw' in c for c in calls))
        self.assertEqual(len(archived), 1)
        self.assertIn('mp4', info)

    def test_original_is_archived_even_when_not_requested(self):
        ok, info, calls, _, _, archived = self._run('@附件 | 让她动 | 3秒', _ev(1))
        self.assertTrue(ok, info)
        self.assertEqual(calls[0]['raw_mode'], 'both')
        self.assertEqual(len(archived), 1, '默认存着，以后能要回去')
        self.assertFalse(any('raw' in c for c in calls), '没要就别发')

    def test_keeping_mp4_can_be_turned_off(self):
        ok, info, calls, _, _, archived = self._run('@附件 | 让她动 | 3秒', _ev(1),
                                                    cfg={'video_keep_mp4': False})
        self.assertTrue(ok, info)
        self.assertIsNone(calls[0]['raw_mode'])
        self.assertEqual(archived, [])

    def test_user_text_asking_for_mp4_counts_too(self):
        logs = []
        ok, info, calls, _, _, _ = self._run('@附件 | 让她动 | 3秒',
                                             _ev(1, content='让她动起来，顺便把mp4发我'),
                                             logs=logs)
        self.assertTrue(ok, info)
        self.assertIn('raw requested by user text', ' '.join(logs))
        self.assertTrue(any('raw' in c for c in calls))


class RawVideoTests(unittest.TestCase):
    """原片（mp4）的存档、查找与取回。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {'video_raw_dir': os.path.join(self.tmp.name, 'videos')}
        self.logs = []
        self.log = lambda *a: self.logs.append(a[0] if len(a) == 1 else a)
        self.ev = {'scene': 'group', 'group_openid': 'g1', 'msg_id': 'm1'}
        self.other = {'scene': 'group', 'group_openid': 'g2'}

    def _archive(self, motion, secs=3, flf=False, data=None):
        sp = {'secs': secs, 'flf': flf, 'motion': motion}
        return video.archive_raw(self.cfg, self.log, self.ev,
                                 data or (b'mp4-' + motion.encode()), 1234, sp, 'attachment')

    def test_archive_writes_file_and_index(self):
        rec = self._archive('她回头挥手')
        self.assertTrue(os.path.isfile(rec['path']))
        with open(rec['path'], 'rb') as f:
            self.assertEqual(f.read(), ('mp4-她回头挥手').encode())
        rows = video.raw_records(self.cfg, self.ev)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['motion'], '她回头挥手')
        self.assertEqual(rows[0]['scope'], 'group:g1')

    def test_same_second_renders_get_different_names(self):
        a = self._archive('一', data=b'aaa')
        b = self._archive('二', data=b'bbb')
        self.assertNotEqual(a['path'], b['path'])
        self.assertEqual(len(video.raw_records(self.cfg, self.ev)), 2)

    def test_prune_deletes_oldest_files(self):
        cfg = dict(self.cfg, video_raw_keep=2)
        paths = []
        for i in range(3):
            sp = {'secs': 3, 'flf': False, 'motion': 'm%d' % i}
            rec = video.archive_raw(cfg, self.log, self.ev, b'x%d' % i, 1, sp)
            paths.append(rec['path'])
        self.assertFalse(os.path.isfile(paths[0]), '超出条数的老片要删掉')
        self.assertTrue(os.path.isfile(paths[2]))
        self.assertEqual(len(video.raw_records(cfg)), 2)

    def test_find_by_number_time_and_text(self):
        self._archive('她睡觉打呼', 4)
        self._archive('雪地下树轻轻雪', 3)
        rows = video.raw_records(self.cfg, self.ev)      # 新→旧
        self.assertEqual(video.find_raw(self.cfg, self.ev, '')['id'], rows[0]['id'])
        self.assertEqual(video.find_raw(self.cfg, self.ev, '最新')['id'], rows[0]['id'])
        self.assertEqual(video.find_raw(self.cfg, self.ev, '2')['id'], rows[1]['id'])
        self.assertEqual(video.find_raw(self.cfg, self.ev, '#1')['id'], rows[0]['id'])
        self.assertIn('睡觉', video.find_raw(self.cfg, self.ev, '睡觉')['motion'])
        self.assertIn('睡觉', video.find_raw(self.cfg, self.ev, '刚才那条睡觉的')['motion'])
        self.assertIsNone(video.find_raw(self.cfg, self.ev, '9'))
        self.assertIsNone(video.find_raw(self.cfg, self.ev, '完没有这个词'))

    def test_records_are_per_scope_and_drop_missing_files(self):
        self._archive('挥手')
        self.assertEqual(len(video.raw_records(self.cfg, self.ev)), 1)
        self.assertEqual(video.raw_records(self.cfg, self.other), [],
                         '别的群存的原片不该被翻出来')
        rec = video.raw_records(self.cfg, self.ev)[0]
        os.remove(rec['path'])
        self.assertEqual(video.raw_records(self.cfg, self.ev), [], '文件没了就不算')

    def test_request_raw_sends_latest(self):
        self._archive('挥手')
        sent = []
        with patch.object(video, 'send_raw_file',
                          lambda c, e, t, l, p, tag='': (sent.append(p), (True, ''))[1]):
            ok, info, sent_media = video.request_raw(self.cfg, self.log, self.ev, '', lambda: 'tok')
        self.assertTrue(ok, info)
        self.assertTrue(sent_media)
        self.assertIn('原始视频发你了', info)
        self.assertEqual(len(sent), 1)

    def test_request_raw_listing_and_unknown_number(self):
        self._archive('她回头')
        self._archive('他挥手')
        ok, info, media = video.request_raw(self.cfg, self.log, self.ev, '有哪些', lambda: 't')
        self.assertTrue(ok)
        self.assertFalse(media, '列表只发文字')
        self.assertIn('1)', info)
        ok, info, _ = video.request_raw(self.cfg, self.log, self.ev, '7', lambda: 't')
        self.assertFalse(ok)
        self.assertIn('没找到', info)

    def test_request_raw_when_nothing_stored(self):
        ok, info, media = video.request_raw(self.cfg, self.log, self.ev, '', lambda: 't')
        self.assertFalse(ok)
        self.assertFalse(media)
        self.assertIn('没存着原片', info)

    def test_send_failure_is_reported_not_swallowed(self):
        self._archive('挥手')
        with patch.object(video, 'send_raw_file', lambda *a, **k: (False, 'QQ 400：太长了')):
            ok, info, media = video.request_raw(self.cfg, self.log, self.ev, '', lambda: 't')
        self.assertFalse(ok)
        self.assertFalse(media)
        self.assertIn('发不出去', info)

    def test_disabled_switch(self):
        self._archive('挥手')
        ok, info, _ = video.request_raw(dict(self.cfg, video_raw_enabled=False),
                                        self.log, self.ev, '', lambda: 't')
        self.assertFalse(ok)
        self.assertIn('没开着', info)

    def test_extract_and_wants_raw(self):
        text = '原片在这哦～' + chr(10) + 'MP4: 2' + chr(10) + 'MP4:'
        clean, q = video.extract_raw(text)
        self.assertEqual(clean, '原片在这哦～')
        self.assertEqual(q, ['2', ''])
        self.assertEqual(video.extract_raw('没有指令行'), ('没有指令行', []))
        self.assertEqual(video.wants_raw('刚才那个动图的mp4发我'), '')
        self.assertEqual(video.wants_raw('第2条原视频给我'), '2')
        self.assertEqual(video.wants_raw('原片列表'), '')
        self.assertIsNone(video.wants_raw('这个是mp4格式的吗？'))
        self.assertIsNone(video.wants_raw('今天天气不错'))

    def test_hint_mentions_the_raw_switch(self):
        h = video.hint()
        self.assertIn('MP4:', h)
        self.assertIn('只要mp4', h)


if __name__ == '__main__':
    unittest.main()

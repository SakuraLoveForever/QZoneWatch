import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from PIL import Image
from qzonewatch.core.avatar_cache import cache_avatar, MAX_BYTES

class AvatarCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stop = threading.Event()
        b = io.BytesIO()
        Image.new('RGB',(80,80),'blue').save(b,'JPEG')
        self.raw = b.getvalue()
    def tearDown(self):
        self.tmp.cleanup()
    def response(self, data=None, status=200):
        response=Mock()
        response.status_code=status
        response.iter_content.return_value=iter([self.raw if data is None else data])
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        return response
    def test_only_public_host_no_credentials_and_png_saved(self):
        with patch('qzonewatch.core.avatar_cache.requests.get',return_value=self.response()) as get:
            self.assertTrue(cache_avatar('12345',self.root,self.stop))
        args,kwargs=get.call_args
        self.assertEqual(args,('https://q1.qlogo.cn/g',))
        self.assertEqual(kwargs['params'],{'b':'qq','nk':'12345','s':'100'})
        self.assertFalse(kwargs['allow_redirects'])
        self.assertNotIn('cookies',kwargs)
        with Image.open(self.root/'avatars'/'12345.png') as image:
            self.assertEqual(image.format,'PNG')
    def test_cancel_and_invalid_uin_do_not_request(self):
        with patch('qzonewatch.core.avatar_cache.requests.get') as get:
            self.stop.set()
            self.assertFalse(cache_avatar('12345',self.root,self.stop))
            with self.assertRaises(ValueError):
                cache_avatar('../12345',self.root,self.stop)
        get.assert_not_called()
    def test_redirect_large_or_invalid_body_preserves_existing_file(self):
        folder=self.root/'avatars'
        folder.mkdir()
        existing=folder/'12345.png'
        existing.write_bytes(b'original')
        for reply in [self.response(status=302),self.response(b'x'*(MAX_BYTES+1)),self.response(b'not an image')]:
            with patch('qzonewatch.core.avatar_cache.requests.get',return_value=reply):
                with self.assertRaises((OSError,ValueError)):
                    cache_avatar('12345',self.root,self.stop)
            self.assertEqual(existing.read_bytes(),b'original')
        self.assertFalse(list(folder.glob('*.part')))
    def test_cancel_during_download_writes_nothing(self):
        reply=self.response()
        def chunks(*args):
            self.stop.set()
            yield self.raw
        reply.iter_content.side_effect=chunks
        with patch('qzonewatch.core.avatar_cache.requests.get',return_value=reply):
            self.assertFalse(cache_avatar('12345',self.root,self.stop))
        self.assertFalse((self.root/'avatars'/'12345.png').exists())

if __name__=='__main__':unittest.main()

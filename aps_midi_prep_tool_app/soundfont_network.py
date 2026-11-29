"""Cancellable, verified HTTP(S), including standalone Windows builds."""

import http.client
import socket
import ssl
import threading
import urllib.request

import certifi


class RequestCancellation:
    """Interrupt a socket blocked in a TLS handshake, header or body read.

    Closing an HTTPResponse from the GUI thread can wait on its buffered-reader
    lock. Interrupt the underlying socket instead; its worker owns cleanup.
    DNS resolution and some OS connect calls may still need to return before
    cancellation completes, so callers must retain the worker until finished.
    """

    def __init__(self, message="Network request cancelled."):
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._sockets = set()
        self._message = message

    def check(self):
        if self._cancelled.is_set():
            raise RuntimeError(self._message)

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        # Winsock may leave a blocking recv asleep after shutdown alone. A
        # socket.close() can also defer closesocket while makefile() holds it.
        # Detach first so closing the handle wakes that read without leaving a
        # second owner that could later close a reused OS socket descriptor.
        try:
            descriptor = sock.detach()
            if descriptor >= 0:
                socket.close(descriptor)
        except OSError:
            pass

    def cancel(self):
        self._cancelled.set()
        with self._lock:
            sockets = tuple(self._sockets)
        for sock in sockets:
            self._shutdown(sock)

    def _track(self, sock):
        with self._lock:
            self._sockets.add(sock)
        if self._cancelled.is_set():
            self._shutdown(sock)
            self.check()
        return sock

    def create_connection(self, address, timeout, source_address=None):
        self.check()
        last_error = None
        for family, kind, protocol, _name, target in socket.getaddrinfo(
            address[0], address[1], 0, socket.SOCK_STREAM
        ):
            self.check()
            sock = socket.socket(family, kind, protocol)
            try:
                self._track(sock)
                sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                self.check()
                return sock
            except OSError as exc:
                last_error = exc
                sock.close()
                self.check()
            except BaseException:
                sock.close()
                raise
        raise last_error or OSError("No address was found for the server.")


class SoundFontRequestCancellation(RequestCancellation):
    def __init__(self):
        super().__init__("SoundFont download cancelled.")


def open_cancellable_url(request, *, timeout, cancellation=None):
    # Frozen Python builds and freshly installed Windows systems may not have
    # downloaded all public CA roots yet. Keep OS/custom roots and supplement
    # them with Mozilla's bundled trust store; never disable TLS verification.
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    if cancellation is None:
        return urllib.request.urlopen(request, timeout=timeout, context=context)

    class CancellableTLSContext:
        def wrap_socket(self, sock, **kwargs):
            # Track the SSLSocket before its potentially blocking handshake;
            # wrap_socket otherwise detaches the raw socket before we can stop it.
            wrapped = context.wrap_socket(sock, do_handshake_on_connect=False, **kwargs)
            try:
                cancellation._track(wrapped)
                wrapped.do_handshake()
                cancellation.check()
                return wrapped
            except BaseException:
                wrapped.close()
                raise

    class HTTPConnection(http.client.HTTPConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = cancellation.create_connection

    class HTTPSConnection(http.client.HTTPSConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = cancellation.create_connection
            self._context = CancellableTLSContext()

    class HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(HTTPConnection, req)

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(HTTPSConnection, req, context=context)

    cancellation.check()
    return urllib.request.build_opener(HTTPHandler(), HTTPSHandler(context=context)).open(
        request, timeout=timeout
    )


open_soundfont_url = open_cancellable_url

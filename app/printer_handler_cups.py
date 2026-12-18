import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import unquote, urlsplit

import cups

import printer_offers
from test_page import test_pdf, test_zpl

# https://www.cups.org/doc/spec-ipp.html printer-type enum
CUPS_PRINTER_REMOTE = 0b10
PRINTER_STATES = {3: 'idle', 4: 'processing', 5: 'stopped'}
JOB_STATES = {3: 'pending', 4: 'held', 5: 'processing', 6: 'stopped', 7: 'canceled', 8: 'aborted', 9: 'completed'}

DIRECT_SCHEMES = ('usb', 'parallel', 'serial')
LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'printer_settings.json')
# options that choose the paper - a printer's saved media replaces the A5 default rather than fighting it
PAPER_OPTIONS = ('media', 'PageSize', 'InputSlot')
LABEL_PRINTER = re.compile(r'zebra|zpl|zdesigner|\btsc\b|label', re.I)
# a label size from the fleet page, e.g. 100x174mm - CUPS wants it as Custom.100x174mm
CUSTOM_SIZE = re.compile(r'^(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)mm$', re.I)


def cups_media(media):
    ''' '100x174mm' -> 'Custom.100x174mm'; anything else (A6, tray-2, Custom.4x6in) is passed through '''
    match = CUSTOM_SIZE.match((media or '').strip())
    return f"Custom.{match[1]}x{match[2]}mm" if match else media


def connection_type(device_uri):
    '''
        'usb' for printers physically plugged into this box, 'network' for everything else we can identify.

        Modern USB printers (new Brothers etc.) are often driven through ipp-usb, which makes them look like
        network printers: ipp://localhost:60000/ipp/print, or a dnssd:// name ending "(USB)".
        cups-browsed's auto-created implicitclass:// queues for printers on the LAN count as network.
    '''
    if not device_uri:
        return 'unknown'
    parts = urlsplit(device_uri)
    scheme = parts.scheme.lower()
    if scheme in DIRECT_SCHEMES:
        return 'usb'
    if scheme == 'hp':      # HPLIP: hp:/usb/... or hp:/net/...
        return 'usb' if parts.path.startswith('/usb/') else 'network'
    if scheme in ('ipp', 'ipps', 'http', 'https') and (parts.hostname or '') in LOCAL_HOSTS:
        return 'usb'
    # ipp-usb announces USB printers by name: dnssd://Brother%20HL-L2400DW%20(USB)._ipp._tcp.local/... or the
    # same name as an ipp:// host
    if scheme in ('dnssd', 'ipp', 'ipps') and '(USB)' in unquote(device_uri):
        return 'usb'
    return 'network'


DEFAULT_PDF_OPTIONS = {
    "fit-to-page": "true",
    "print-color-mode": "color",
    "media": "A5",  # Explicitly set size, don't auto-detect
    "PageSize": "A5",
}


class PrinterHandler():
    '''
        Opens a fresh CUPS connection per call - pycups connections aren't thread safe, and print jobs and
        fleet commands run on different threads.
    '''

    def __init__(self, connections=('usb',)):
        # which printers get offered to the OMS by enumerate - see PRINTER_CONNECTIONS in example.env
        self.connections = set(connections)
        self.settings_lock = threading.Lock()

    def _conn(self):
        return cups.Connection()

    def _load_settings(self):
        try:
            with open(SETTINGS_FILE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_settings(self, settings):
        tmp = SETTINGS_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(settings, f, indent=2)
        os.replace(tmp, SETTINGS_FILE)

    def pdf_options(self, printer, options=None):
        '''
            What a PDF job is sent with: the A5 defaults, then the printer's saved options from the fleet page (e.g.
            media=tray-2 for an office printer), then anything the job itself asks for.
        '''
        opts = dict(DEFAULT_PDF_OPTIONS)
        saved = self._load_settings().get(printer, {})
        if any(k in saved for k in PAPER_OPTIONS):
            for k in PAPER_OPTIONS:
                opts.pop(k, None)
        opts.update(saved)
        if options:
            opts.update({str(k): str(v) for k, v in options.items()})
        if opts.get('media'):
            opts['media'] = cups_media(opts['media'])
        return opts

    def print(self, printer, filename, raw=False, options=None):
        if raw:
            opts = {"RAW": "TRUE"}
            if options:
                opts.update({str(k): str(v) for k, v in options.items()})
        else:
            opts = self.pdf_options(printer, options)
        return self._conn().printFile(printer, filename, "AUTO", opts)

    def _local_printers(self, conn):
        # shared printers from other boxes show up as remote - other clients already advertise those
        return {k: v for k, v in conn.getPrinters().items() if not v['printer-type'] & CUPS_PRINTER_REMOTE}

    def enumerate_printers(self):
        offers = printer_offers.load()
        return [name for name, p in self._local_printers(self._conn()).items()
                if printer_offers.is_offered(name, connection_type(p.get('device-uri')), self.connections, offers)]

    def _require_printer(self, conn, name):
        if name not in self._local_printers(conn):
            raise ValueError(f"No local printer called {name!r}")

    # --- fleet management ---

    def printer_details(self):
        conn = self._conn()
        printers = self._local_printers(conn)
        default = conn.getDefault()
        settings = self._load_settings()
        offers = printer_offers.load()
        queued = {}
        for job in self._jobs(conn, 'not-completed'):
            queued[job['printer']] = queued.get(job['printer'], 0) + 1
        return [{
            'name': name,
            'state': PRINTER_STATES.get(p.get('printer-state'), p.get('printer-state')),
            'state_message': p.get('printer-state-message') or '',
            'state_reasons': [r for r in p.get('printer-state-reasons', []) if r != 'none'],
            'accepting': p.get('printer-is-accepting-jobs', True),
            'shared': p.get('printer-is-shared', False),
            'device_uri': p.get('device-uri'),
            'connection': connection_type(p.get('device-uri')),
            'offered': printer_offers.is_offered(name, connection_type(p.get('device-uri')), self.connections, offers),
            'offer_override': offers.get(name),
            'make_model': p.get('printer-make-and-model'),
            'info': p.get('printer-info'),
            'location': p.get('printer-location'),
            'default': name == default,
            'queued_jobs': queued.get(name, 0),
            'options': settings.get(name, {}),
        } for name, p in sorted(printers.items())]

    def _jobs(self, conn, which='not-completed', printer=None):
        attrs = ['job-id', 'job-name', 'job-state', 'job-state-reasons', 'job-printer-uri', 'time-at-creation',
                 'time-at-completed', 'job-originating-user-name', 'job-printer-state-message']
        jobs = []
        for job_id, j in conn.getJobs(which_jobs=which, my_jobs=False, requested_attributes=attrs).items():
            job_printer = (j.get('job-printer-uri') or '').rsplit('/', 1)[-1]
            if printer and job_printer != printer:
                continue
            jobs.append({
                'id': job_id,
                'printer': job_printer,
                'name': j.get('job-name'),
                'state': JOB_STATES.get(j.get('job-state'), j.get('job-state')),
                'state_reasons': j.get('job-state-reasons'),
                'message': j.get('job-printer-state-message'),
                'user': j.get('job-originating-user-name'),
                'created': j.get('time-at-creation'),
                'completed': j.get('time-at-completed'),
            })
        return sorted(jobs, key=lambda j: j['id'], reverse=True)

    def list_jobs(self, which='not-completed', printer=None, limit=50):
        return self._jobs(self._conn(), which, printer)[:limit]

    def cancel_job(self, job_id):
        self._conn().cancelJob(int(job_id), purge_job=False)

    def purge_jobs(self, printer):
        conn = self._conn()
        self._require_printer(conn, printer)
        conn.cancelAllJobs(name=printer, purge_jobs=True)

    def enable_printer(self, printer):
        ''' CUPS stops a queue after a backend error and it stays stopped until someone resumes it '''
        conn = self._conn()
        self._require_printer(conn, printer)
        conn.enablePrinter(printer)
        conn.acceptJobs(printer)

    def disable_printer(self, printer, reason=''):
        conn = self._conn()
        self._require_printer(conn, printer)
        conn.disablePrinter(printer, reason=reason)

    def test_print(self, printer):
        '''
            Queues with a driver get CUPS' own test page.  Raw queues have nothing to render it, so the printer gets
            the banner template as text ("#PDF-BANNER  Template default-testpage.pdf") - send them our own page
            instead: ZPL for label printers, otherwise a PDF through the normal print path so the saved tray applies.
        '''
        conn = self._conn()
        self._require_printer(conn, printer)
        p = conn.getPrinters()[printer]
        try:
            os.remove(conn.getPPD(printer))
        except cups.IPPError:
            described = ' '.join(str(p.get(k) or '') for k in ('printer-info', 'device-uri', 'printer-location'))
            if LABEL_PRINTER.search(f"{printer} {described}"):
                return self._print_bytes(printer, test_zpl(printer), '.zpl', raw=True)
            return self._print_bytes(printer, test_pdf(printer), '.pdf', raw=False)
        return conn.printTestPage(printer)

    def _print_bytes(self, printer, data, suffix, raw):
        fd, path = tempfile.mkstemp(prefix='printer_test_', suffix=suffix)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            return self.print(printer, path, raw=raw)
        finally:
            os.remove(path)

    def list_devices(self, timeout=10):
        devices = self._conn().getDevices(timeout=timeout)
        return sorted([{
            'uri': uri,
            'class': d.get('device-class'),
            'info': d.get('device-info'),
            'make_model': d.get('device-make-and-model'),
            'id': d.get('device-id'),
        } for uri, d in devices.items()], key=lambda d: (d['class'] != 'direct', d['uri']))

    def list_drivers(self, search='', limit=200):
        terms = search.lower().split()
        drivers = []
        for ppd, d in self._conn().getPPDs().items():
            make_model = d.get('ppd-make-and-model', '')
            if all(t in f"{make_model} {ppd}".lower() for t in terms):
                drivers.append({'ppd': ppd, 'make_model': make_model, 'language': d.get('ppd-natural-language')})
        drivers.sort(key=lambda d: d['make_model'])
        return {'total': len(drivers), 'drivers': drivers[:limit]}

    def add_printer(self, name, uri, driver='everywhere', info='', location='', options=None, shared=False,
                    make_default=False):
        '''
            driver: 'everywhere' (driverless IPP), 'raw' (ZPL/label printers fed raw data), or a ppd name from list_drivers
        '''
        conn = self._conn()
        if driver == 'everywhere':
            self._add_driverless(name, uri, info or name, location)
        else:
            kwargs = {'device': uri, 'info': info or name, 'location': location}
            if driver and driver != 'raw':
                kwargs['ppdname'] = driver
            conn.addPrinter(name, **kwargs)
        conn.setPrinterShared(name, bool(shared))
        conn.enablePrinter(name)
        conn.acceptJobs(name)
        if options:
            self.set_options(name, options)
        if make_default:
            conn.setDefault(name)

    def _add_driverless(self, name, uri, info, location):
        '''
            'everywhere' is something lpadmin does itself - it asks the printer for its capabilities and writes the
            PPD before talking to cupsd.  Sent to cupsd as a ppd-name it's just an unknown driver file, which comes
            back as "server-error-internal-error", so this has to go through lpadmin.
        '''
        if uri.startswith('driverless:'):       # cups-filters' driverless backend lists ipp URIs behind this prefix
            uri = uri[len('driverless:'):]
        lpadmin = shutil.which('lpadmin') or '/usr/sbin/lpadmin'     # sbin isn't always on PATH
        cmd = [lpadmin, '-p', name, '-v', uri, '-m', 'everywhere', '-D', info]
        if location:
            cmd += ['-L', location]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Driverless setup timed out asking {uri} for its capabilities - is it on?")
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip() or f"lpadmin exited {result.returncode}"
            raise RuntimeError(f"Driverless setup failed: {detail}. Printers that only speak IPP 1.1 (e.g. Fuji "
                               "Xerox ApeosPort-V) can't be set up driverless: add them as Raw if they print PDFs "
                               "themselves, or pick a specific driver.")

    def remove_printer(self, printer):
        conn = self._conn()
        self._require_printer(conn, printer)
        conn.deletePrinter(printer)
        printer_offers.remove(printer)
        with self.settings_lock:
            settings = self._load_settings()
            if settings.pop(printer, None) is not None:
                self._save_settings(settings)

    def rename_printer(self, printer, new_name):
        '''
            CUPS can't rename a queue, so re-create it under the new name with the same device, driver (PPD, which
            also carries its default options) and settings, then delete the old one.
        '''
        conn = self._conn()
        printers = self._local_printers(conn)
        if printer not in printers:
            raise ValueError(f"No local printer called {printer!r}")
        if new_name in conn.getPrinters():
            raise ValueError(f"There's already a printer called {new_name!r}")
        if any(j['printer'] == printer for j in self._jobs(conn, 'not-completed')):
            raise ValueError(f"{printer} has queued jobs - let them finish or clear the queue first")
        p = printers[printer]
        try:
            ppd = conn.getPPD(printer)
        except cups.IPPError:
            ppd = None      # raw queue, no driver
        try:
            conn.addPrinter(new_name, filename=ppd, device=p['device-uri'], info=p.get('printer-info') or new_name,
                            location=p.get('printer-location') or '')
        finally:
            if ppd:
                os.remove(ppd)
        conn.setPrinterShared(new_name, bool(p.get('printer-is-shared', False)))
        conn.enablePrinter(new_name)
        conn.acceptJobs(new_name)
        if conn.getDefault() == printer:
            conn.setDefault(new_name)
        conn.deletePrinter(printer)
        printer_offers.rename(printer, new_name)
        with self.settings_lock:
            settings = self._load_settings()
            if printer in settings:
                settings[new_name] = settings.pop(printer)
                self._save_settings(settings)

    def set_default(self, printer):
        conn = self._conn()
        self._require_printer(conn, printer)
        conn.setDefault(printer)

    def set_options(self, printer, options):
        '''
            PDF options for this printer, stored locally and sent with every PDF job (see pdf_options) - CUPS queue
            defaults alone don't work because jobs carry the A5 defaults, which override them.  An empty value
            clears an option.  e.g. {"media": "tray-2"}, {"media": "A5"} or a label size {"media": "100x174mm"}
        '''
        conn = self._conn()
        self._require_printer(conn, printer)
        with self.settings_lock:
            settings = self._load_settings()
            current = settings.get(printer, {})
            for option, value in options.items():
                if value in (None, ''):
                    current.pop(option, None)
                else:
                    current[option] = str(value)
            if current:
                settings[printer] = current
            else:
                settings.pop(printer, None)
            self._save_settings(settings)


if __name__ == '__main__':
    p = PrinterHandler()
    print(p.enumerate_printers())

/*
 * xhelper — minimal X11/XTEST input + screen capture helper for dsh-desktop-control.
 *
 * Reads newline-delimited commands from stdin, writes one JSON-ish line per
 * command to stdout ("OK ..." / "ERR ..."). All coordinates are absolute
 * pixels in the X screen coordinate space (multi-monitor aware).
 *
 * Commands:
 *   PING                          -> OK pong
 *   POS                           -> OK <x> <y>
 *   MOVE <x> <y>                  -> OK (warp pointer, XTestFakeMotionEvent)
 *   BTN <1|2|3|4|5|8|9> <0|1>     -> OK (button press/release; 4/5 = wheel up/down)
 *   KEY <keysym> <0|1>            -> OK (press/release by keysym; remaps a spare
 *                                        keycode when the sym is not bound)
 *   TYPEKEY <keysym>              -> OK (press+release with small delay)
 *   SCREEN                        -> OK <width> <height>
 *   MONITORS                      -> OK <n> then n lines "M <name> <x> <y> <w> <h> <primary>" then END
 *   GRAB <x> <y> <w> <h> <path>   -> OK (XGetImage region -> PNG via stb-less raw PPM? no: writes PNG with libpng-free minimal encoder)
 *   FOCUS                         -> OK <window-id> <name>
 *   WINDOWS                       -> OK <n> then n lines "W <id> <x> <y> <w> <h> <pid?> <name>" then END
 *   ACTIVATE <window-id>          -> OK (EWMH _NET_ACTIVE_WINDOW message)
 *   FLUSH                         -> OK
 *
 * GRAB writes a binary PPM (P6) file; the Python side converts to PNG/JPEG.
 * PPM keeps this helper dependency-free (only libX11/libXtst/libXrandr).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/Xatom.h>
#include <X11/keysym.h>
#include <X11/extensions/XTest.h>
#include <X11/extensions/Xrandr.h>

static Display *dpy;
static Window root;
static int screen;

/* Cached keyboard mapping: keycode -> keysym columns. Refreshed on demand. */
static KeySym *kb_map = NULL;
static int kb_min = 0, kb_max = 0, kb_per = 0;

static void kb_refresh(void) {
    if (kb_map) { XFree(kb_map); kb_map = NULL; }
    XDisplayKeycodes(dpy, &kb_min, &kb_max);
    kb_map = XGetKeyboardMapping(dpy, kb_min, kb_max - kb_min + 1, &kb_per);
}

/* Shift-level (column) at which a keysym sits on a keycode, or -1. */
static int sym_level(KeyCode kc, KeySym sym) {
    if (!kb_map) kb_refresh();
    if (!kb_map || kc < kb_min || kc > kb_max) return -1;
    KeySym *row = kb_map + (kc - kb_min) * kb_per;
    for (int i = 0; i < kb_per; i++) if (row[i] == sym) return i;
    return -1;
}

/* Find a keycode bound to the keysym at any level; else remap a spare keycode.
 * Never trusts XKeysymToKeycode alone: it returns the lowercase partner for
 * uppercase letters and shifted symbols, which types the wrong character. */
static KeyCode keycode_for(KeySym sym, int *scratch_out, int *level_out) {
    *scratch_out = 0;
    *level_out = 0;
    if (!kb_map) kb_refresh();
    if (kb_map) {
        for (int kc = kb_min; kc <= kb_max; kc++) {
            KeySym *row = kb_map + (kc - kb_min) * kb_per;
            for (int i = 0; i < kb_per; i++) {
                if (row[i] == sym) { *level_out = i; return (KeyCode)kc; }
            }
        }
    }
    /* Remap: find a keycode whose every level is NoSymbol. */
    if (!kb_map) return 0;
    KeyCode spare = 0;
    for (int kc = kb_min; kc <= kb_max; kc++) {
        int empty = 1;
        KeySym *row = kb_map + (kc - kb_min) * kb_per;
        for (int i = 0; i < kb_per; i++) if (row[i] != NoSymbol) { empty = 0; break; }
        if (empty) { spare = (KeyCode)kc; break; }
    }
    if (!spare) spare = (KeyCode)kb_max; /* last resort: clobber highest keycode */
    KeySym newmap[2];
    newmap[0] = sym; newmap[1] = sym;
    XChangeKeyboardMapping(dpy, spare, 2, newmap, 1);
    XSync(dpy, False);
    usleep(20000); /* let clients notice the mapping change */
    kb_refresh();
    *scratch_out = 1;
    *level_out = 0;
    return spare;
}

static void restore_keycode(KeyCode kc) {
    KeySym none[2] = { NoSymbol, NoSymbol };
    XChangeKeyboardMapping(dpy, kc, 2, none, 1);
    XSync(dpy, False);
    kb_refresh();
}

static void send_key(KeySym sym, Bool press) {
    int scratch = 0;
    int level = 0;
    KeyCode kc = keycode_for(sym, &scratch, &level);
    if (!kc) { fprintf(stderr, "no keycode for sym %lx\n", sym); return; }
    /* Levels 1/3 need Shift; levels 2/3 need Mode_switch (AltGr). Hold the
     * modifier around the key so shifted characters type correctly. */
    int need_shift = (level == 1 || level == 3);
    int need_altgr = (level >= 2);
    KeyCode shift_kc = XKeysymToKeycode(dpy, XK_Shift_L);
    KeyCode altgr_kc = XKeysymToKeycode(dpy, XK_ISO_Level3_Shift);
    if (press && need_altgr && altgr_kc) XTestFakeKeyEvent(dpy, altgr_kc, True, CurrentTime);
    if (press && need_shift && shift_kc) XTestFakeKeyEvent(dpy, shift_kc, True, CurrentTime);
    XTestFakeKeyEvent(dpy, kc, press, CurrentTime);
    if (!press && need_shift && shift_kc) XTestFakeKeyEvent(dpy, shift_kc, False, CurrentTime);
    if (!press && need_altgr && altgr_kc) XTestFakeKeyEvent(dpy, altgr_kc, False, CurrentTime);
    XFlush(dpy);
    if (scratch && !press) restore_keycode(kc);
}

/* Write P6 PPM of an XImage region (assumes 24/32-bit TrueColor). */
static int grab_ppm(int x, int y, int w, int h, const char *path) {
    if (w <= 0 || h <= 0) return 0;
    XImage *img = XGetImage(dpy, root, x, y, (unsigned)w, (unsigned)h, AllPlanes, ZPixmap);
    if (!img) return 0;
    FILE *f = fopen(path, "wb");
    if (!f) { XDestroyImage(img); return 0; }
    fprintf(f, "P6\n%d %d\n255\n", w, h);
    unsigned long rmask = img->red_mask, gmask = img->green_mask, bmask = img->blue_mask;
    int rshift = 0, gshift = 0, bshift = 0;
    while (rmask && !(rmask & 1)) { rmask >>= 1; rshift++; }
    while (gmask && !(gmask & 1)) { gmask >>= 1; gshift++; }
    while (bmask && !(bmask & 1)) { bmask >>= 1; bshift++; }
    unsigned char *row = malloc((size_t)w * 3);
    for (int j = 0; j < h; j++) {
        for (int i = 0; i < w; i++) {
            unsigned long px = XGetPixel(img, i, j);
            row[i*3+0] = (unsigned char)((px & img->red_mask) >> rshift);
            row[i*3+1] = (unsigned char)((px & img->green_mask) >> gshift);
            row[i*3+2] = (unsigned char)((px & img->blue_mask) >> bshift);
        }
        fwrite(row, 1, (size_t)w * 3, f);
    }
    free(row);
    fclose(f);
    XDestroyImage(img);
    return 1;
}

static void print_window_name(Window w, char *buf, size_t cap) {
    buf[0] = 0;
    Atom net_wm_name = XInternAtom(dpy, "_NET_WM_NAME", False);
    Atom utf8 = XInternAtom(dpy, "UTF8_STRING", False);
    Atom actual_type; int actual_format; unsigned long nitems, bytes_after;
    unsigned char *prop = NULL;
    if (XGetWindowProperty(dpy, w, net_wm_name, 0, 1024, False, utf8,
                           &actual_type, &actual_format, &nitems, &bytes_after, &prop) == Success && prop) {
        snprintf(buf, cap, "%s", (char*)prop);
        XFree(prop);
    } else {
        char *name = NULL;
        if (XFetchName(dpy, w, &name) && name) { snprintf(buf, cap, "%s", name); XFree(name); }
    }
    for (char *p = buf; *p; p++) if (*p == '\n' || *p == '\r' || *p == '\t') *p = ' ';
}

int main(void) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    dpy = XOpenDisplay(NULL);
    if (!dpy) { printf("ERR cannot open display (set DISPLAY)\n"); return 1; }
    screen = DefaultScreen(dpy);
    root = RootWindow(dpy, screen);
    int event_base, error_base, major, minor;
    if (!XTestQueryExtension(dpy, &event_base, &error_base, &major, &minor)) {
        printf("ERR XTEST extension unavailable\n"); return 1;
    }
    char line[4096];
    while (fgets(line, sizeof(line), stdin)) {
        char cmd[64] = {0};
        sscanf(line, "%63s", cmd);
        if (!strcmp(cmd, "PING")) {
            printf("OK pong\n");
        } else if (!strcmp(cmd, "POS")) {
            Window r, c; int rx, ry, wx, wy; unsigned mask;
            XQueryPointer(dpy, root, &r, &c, &rx, &ry, &wx, &wy, &mask);
            printf("OK %d %d\n", rx, ry);
        } else if (!strcmp(cmd, "MOVE")) {
            int x, y;
            if (sscanf(line, "%*s %d %d", &x, &y) == 2) {
                XTestFakeMotionEvent(dpy, screen, x, y, CurrentTime);
                XFlush(dpy);
                printf("OK\n");
            } else printf("ERR bad MOVE\n");
        } else if (!strcmp(cmd, "BTN")) {
            int b, down;
            if (sscanf(line, "%*s %d %d", &b, &down) == 2) {
                XTestFakeButtonEvent(dpy, (unsigned)b, down ? True : False, CurrentTime);
                XFlush(dpy);
                printf("OK\n");
            } else printf("ERR bad BTN\n");
        } else if (!strcmp(cmd, "KEY")) {
            unsigned long sym; int down;
            if (sscanf(line, "%*s %lu %d", &sym, &down) == 2) {
                send_key((KeySym)sym, down ? True : False);
                printf("OK\n");
            } else printf("ERR bad KEY\n");
        } else if (!strcmp(cmd, "TYPEKEY")) {
            unsigned long sym;
            if (sscanf(line, "%*s %lu", &sym) == 1) {
                send_key((KeySym)sym, True);
                usleep(12000);
                send_key((KeySym)sym, False);
                printf("OK\n");
            } else printf("ERR bad TYPEKEY\n");
        } else if (!strcmp(cmd, "SCREEN")) {
            printf("OK %d %d\n", DisplayWidth(dpy, screen), DisplayHeight(dpy, screen));
        } else if (!strcmp(cmd, "MONITORS")) {
            XRRScreenResources *res = XRRGetScreenResourcesCurrent(dpy, root);
            if (!res) { printf("ERR no randr resources\n"); continue; }
            int n = 0;
            for (int i = 0; i < res->noutput; i++) {
                XRROutputInfo *oi = XRRGetOutputInfo(dpy, res, res->outputs[i]);
                if (oi && oi->connection == RR_Connected && oi->crtc) {
                    XRRCrtcInfo *ci = XRRGetCrtcInfo(dpy, res, oi->crtc);
                    if (ci) n++;
                    if (ci) XRRFreeCrtcInfo(ci);
                }
                if (oi) XRRFreeOutputInfo(oi);
            }
            printf("OK %d\n", n);
            RROutput primary = XRRGetOutputPrimary(dpy, root);
            for (int i = 0; i < res->noutput; i++) {
                XRROutputInfo *oi = XRRGetOutputInfo(dpy, res, res->outputs[i]);
                if (oi && oi->connection == RR_Connected && oi->crtc) {
                    XRRCrtcInfo *ci = XRRGetCrtcInfo(dpy, res, oi->crtc);
                    if (ci) {
                        printf("M %s %d %d %u %u %d\n", oi->name, ci->x, ci->y, ci->width, ci->height,
                               res->outputs[i] == primary ? 1 : 0);
                        XRRFreeCrtcInfo(ci);
                    }
                }
                if (oi) XRRFreeOutputInfo(oi);
            }
            printf("END\n");
            XRRFreeScreenResources(res);
        } else if (!strcmp(cmd, "GRAB")) {
            int x, y, w, h; char path[3072];
            if (sscanf(line, "%*s %d %d %d %d %3071s", &x, &y, &w, &h, path) == 5) {
                if (grab_ppm(x, y, w, h, path)) printf("OK\n");
                else printf("ERR grab failed\n");
            } else printf("ERR bad GRAB\n");
        } else if (!strcmp(cmd, "FOCUS")) {
            Window w; int revert;
            XGetInputFocus(dpy, &w, &revert);
            char name[1024] = {0};
            if (w && w != None && w != PointerRoot) print_window_name(w, name, sizeof(name));
            printf("OK %lu %s\n", (unsigned long)w, name);
        } else if (!strcmp(cmd, "WINDOWS")) {
            Atom clients = XInternAtom(dpy, "_NET_CLIENT_LIST_STACKING", False);
            Atom actual_type; int actual_format; unsigned long nitems, bytes_after;
            unsigned char *prop = NULL;
            if (XGetWindowProperty(dpy, root, clients, 0, 4096, False, XA_WINDOW,
                                   &actual_type, &actual_format, &nitems, &bytes_after, &prop) != Success || !prop) {
                printf("ERR no client list\n"); continue;
            }
            Window *wins = (Window*)prop;
            printf("OK %lu\n", nitems);
            for (unsigned long i = 0; i < nitems; i++) {
                XWindowAttributes wa;
                if (!XGetWindowAttributes(dpy, wins[i], &wa)) continue;
                if (wa.map_state != IsViewable) continue;
                char name[1024] = {0};
                print_window_name(wins[i], name, sizeof(name));
                Window child; int wx = wa.x, wy = wa.y;
                XTranslateCoordinates(dpy, wins[i], root, 0, 0, &wx, &wy, &child);
                printf("W %lu %d %d %d %d %s\n", (unsigned long)wins[i], wx, wy, wa.width, wa.height, name);
            }
            printf("END\n");
            XFree(prop);
        } else if (!strcmp(cmd, "ACTIVATE")) {
            unsigned long wid;
            if (sscanf(line, "%*s %lu", &wid) == 1) {
                XEvent ev; memset(&ev, 0, sizeof(ev));
                ev.xclient.type = ClientMessage;
                ev.xclient.window = (Window)wid;
                ev.xclient.message_type = XInternAtom(dpy, "_NET_ACTIVE_WINDOW", False);
                ev.xclient.format = 32;
                ev.xclient.data.l[0] = 2; /* source: pager */
                ev.xclient.data.l[1] = CurrentTime;
                XSendEvent(dpy, root, False, SubstructureNotifyMask | SubstructureRedirectMask, &ev);
                XFlush(dpy);
                printf("OK\n");
            } else printf("ERR bad ACTIVATE\n");
        } else if (!strcmp(cmd, "FLUSH")) {
            XFlush(dpy);
            printf("OK\n");
        } else if (cmd[0]) {
            printf("ERR unknown command %s\n", cmd);
        }
    }
    XCloseDisplay(dpy);
    return 0;
}

/* Decode a GTK RGB(A) pixel buffer on stdin. Only a single distinct payload is accepted. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "quirc.h"

static int decode(struct quirc *reader) {
    struct quirc_data first, data;
    struct quirc_code code;
    int found = 0;
    for (int i = 0; i < quirc_count(reader); ++i) {
        quirc_extract(reader, i, &code);
        if (quirc_decode(&code, &data)) {
            quirc_flip(&code);
            if (quirc_decode(&code, &data)) continue;
        }
        if (found && (first.payload_len != data.payload_len ||
                      memcmp(first.payload, data.payload, data.payload_len))) return 3;
        first = data;
        found = 1;
    }
    if (!found) return 2;
    return fwrite(first.payload, 1, first.payload_len, stdout) == (size_t)first.payload_len ? 0 : 1;
}

int main(int argc, char **argv) {
    if (argc != 5) return 1;
    int w = atoi(argv[1]), h = atoi(argv[2]), channels = atoi(argv[3]), stride = atoi(argv[4]);
    if (w < 1 || h < 1 || w > 4096 || h > 4096 || (channels != 3 && channels != 4) ||
        stride < w * channels || stride > w * channels + 16) return 1;
    struct quirc *reader = quirc_new();
    if (!reader || quirc_resize(reader, w, h) < 0) return 1;
    unsigned char row[4096 * 4 + 16];
    unsigned char *gray = quirc_begin(reader, NULL, NULL);
    for (int y = 0; y < h; ++y) {
        size_t count = y + 1 == h ? w * channels : stride;
        if (fread(row, 1, count, stdin) != count) return 1;
        for (int x = 0; x < w; ++x) {
            const unsigned char *p = &row[x * channels];
            int luminance = (77 * p[0] + 150 * p[1] + 29 * p[2]) >> 8;
            if (channels == 4) luminance = 255 - ((255 - luminance) * p[3] / 255);
            *gray++ = luminance;
        }
    }
    quirc_end(reader);
    int status = decode(reader);
    quirc_destroy(reader);
    return status;
}

#define _XOPEN_SOURCE 700
#include <errno.h>
#include <glob.h>
#include <stdbool.h>
#include <signal.h>
#include <sys/sysmacros.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <spawn.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <sane/sane.h>
#include <sane/saneopts.h>

extern char **environ;

#ifndef R10_SYSTEM_WORKER
#define R10_SYSTEM_WORKER "/usr/local/libexec/canon-r10/r10-sane-worker"
#endif

enum { LETTER_DPI_LOW = 150, LETTER_DPI_HIGH = 300 };

typedef struct {
    FILE *frame;
    SANE_Parameters parameters;
    size_t remaining;
    SANE_Word dpi;
    SANE_Bool confirm_sheet;
    bool next_sheet;
    bool duplex;
    bool buffered_back;
    bool back_ready;
    volatile sig_atomic_t cancelled;
} R10;

static R10 *owner;
static const SANE_Device device = {"r10", "Canon", "imageFORMULA R10", "sheetfed scanner"};
static const SANE_Device *devices[] = {NULL, NULL};
static const SANE_Word resolutions[] = {2, LETTER_DPI_LOW, LETTER_DPI_HIGH};
static const SANE_String_Const sources[] = {"ADF", "ADF Duplex", NULL};
static const SANE_Option_Descriptor options[] = {
    {"", SANE_TITLE_NUM_OPTIONS, SANE_DESC_NUM_OPTIONS,
     SANE_TYPE_INT, SANE_UNIT_NONE, sizeof(SANE_Word), SANE_CAP_SOFT_DETECT,
     SANE_CONSTRAINT_NONE, {NULL}},
    {SANE_NAME_SCAN_RESOLUTION, SANE_TITLE_SCAN_RESOLUTION, SANE_DESC_SCAN_RESOLUTION,
     SANE_TYPE_INT, SANE_UNIT_DPI, sizeof(SANE_Word), SANE_CAP_SOFT_DETECT | SANE_CAP_SOFT_SELECT,
     SANE_CONSTRAINT_WORD_LIST, {.word_list = resolutions}},
    {SANE_NAME_SCAN_Y_RESOLUTION, SANE_TITLE_SCAN_Y_RESOLUTION, SANE_DESC_SCAN_Y_RESOLUTION,
     SANE_TYPE_INT, SANE_UNIT_DPI, sizeof(SANE_Word), SANE_CAP_SOFT_DETECT | SANE_CAP_SOFT_SELECT,
     SANE_CONSTRAINT_WORD_LIST, {.word_list = resolutions}},
    {"confirm-sheet", "Confirm sheet loaded",
     "Attempt a single scan when the panel cannot confirm the loaded sheet.",
     SANE_TYPE_BOOL, SANE_UNIT_NONE, sizeof(SANE_Word),
     SANE_CAP_SOFT_DETECT | SANE_CAP_SOFT_SELECT, SANE_CONSTRAINT_NONE, {NULL}},
    {SANE_NAME_SCAN_SOURCE, SANE_TITLE_SCAN_SOURCE, SANE_DESC_SCAN_SOURCE,
     SANE_TYPE_STRING, SANE_UNIT_NONE, sizeof("ADF Duplex"),
     SANE_CAP_SOFT_DETECT | SANE_CAP_SOFT_SELECT, SANE_CONSTRAINT_STRING_LIST,
     {.string_list = sources}},
};

static bool sysfs_equals(const char *directory, const char *attribute, const char *value)
{
    char path[4096];
    char text[32];
    if (snprintf(path, sizeof(path), "%s/%s", directory, attribute) >= (int)sizeof(path))
        return false;
    FILE *entry = fopen(path, "r");
    if (!entry)
        return false;
    bool equal = fscanf(entry, "%31s", text) == 1 && strcmp(text, value) == 0;
    fclose(entry);
    return equal;
}

static const char *worker_path(void)
{
    const char *override = getenv("R10_SANE_WORKER");
    return override ? override : R10_SYSTEM_WORKER;
}

static bool is_r10_disk(const char *path)
{
    struct stat info;
    char sysfs[128];
    char scsi_path[160];

    if (path[0] != '/' || stat(path, &info) || !S_ISBLK(info.st_mode))
        return false;
    snprintf(sysfs, sizeof(sysfs), "/sys/dev/block/%u:%u", major(info.st_rdev), minor(info.st_rdev));
    if (!sysfs_equals(sysfs, "size", "16384"))
        return false;
    snprintf(scsi_path, sizeof(scsi_path), "%s/device", sysfs);
    char *scsi = realpath(scsi_path, NULL);
    if (!scsi)
        return false;
    const char *lun = strrchr(scsi, ':');
    bool lun_zero = lun && strcmp(lun, ":0") == 0;
    free(scsi);
    if (!lun_zero)
        return false;
    char *node = realpath(sysfs, NULL);
    if (!node)
        return false;
    bool match = false;
    for (char *slash; (slash = strrchr(node, '/')) && slash != node;) {
        *slash = '\0';
        if (sysfs_equals(node, "idVendor", "1083") && sysfs_equals(node, "idProduct", "167f")) {
            match = true;
            break;
        }
    }
    free(node);
    return match;
}

static char *find_device(void)
{
    const char *worker = worker_path();
    if (worker[0] != '/' || access(worker, X_OK))
        return NULL;
    const char *override = getenv("R10_SANE_DEVICE");
    if (override)
        return is_r10_disk(override) ? strdup(override) : NULL;

    glob_t paths = {0};
    char *disk = NULL;
    if (glob("/dev/sd*", 0, NULL, &paths) == 0) {
        for (size_t i = 0; i < paths.gl_pathc; ++i) {
            if (!is_r10_disk(paths.gl_pathv[i]))
                continue;
            if (disk) {
                free(disk);
                disk = NULL;
                break;
            }
            disk = strdup(paths.gl_pathv[i]);
            if (!disk)
                break;
        }
    }
    globfree(&paths);
    return disk;
}

static void set_resolution(R10 *scan, SANE_Word dpi)
{
    scan->dpi = dpi;
    int width = dpi * 17 / 2;
    scan->parameters = (SANE_Parameters){SANE_FRAME_RGB, SANE_TRUE, width * 3,
                                        width, dpi * 11, 8};
}

static void close_frame(R10 *scan)
{
    if (scan->frame)
        fclose(scan->frame);
    scan->frame = NULL;
    scan->remaining = 0;
    scan->buffered_back = false;
    scan->back_ready = false;
}

SANE_Status sane_r10_init(SANE_Int *version, SANE_Auth_Callback authorize)
{
    (void)authorize;
    if (version)
        *version = SANE_VERSION_CODE(SANE_CURRENT_MAJOR, SANE_CURRENT_MINOR, 0);
    return SANE_STATUS_GOOD;
}

void sane_r10_exit(void)
{
    if (owner) {
        close_frame(owner);
        free(owner);
        owner = NULL;
    }
}

SANE_Status sane_r10_get_devices(const SANE_Device ***list, SANE_Bool local_only)
{
    (void)local_only;
    char *disk = find_device();
    devices[0] = disk ? &device : NULL;
    free(disk);
    *list = devices;
    return SANE_STATUS_GOOD;
}

SANE_Status sane_r10_open(SANE_String_Const name, SANE_Handle *handle)
{
    if (*name && strcmp(name, device.name))
        return SANE_STATUS_INVAL;
    char *disk = find_device();
    if (!disk)
        return SANE_STATUS_INVAL;
    free(disk);
    if (owner)
        return SANE_STATUS_DEVICE_BUSY;
    owner = calloc(1, sizeof(*owner));
    if (!owner)
        return SANE_STATUS_NO_MEM;
    const char *confirm = getenv("R10_SANE_CONFIRM_SHEET");
    owner->confirm_sheet = confirm ? strcmp(confirm, "1") == 0 : !getenv("R10_SANE_WORKER");
    set_resolution(owner, LETTER_DPI_LOW);
    *handle = owner;
    return SANE_STATUS_GOOD;
}

void sane_r10_close(SANE_Handle handle)
{
    if (handle == owner)
        sane_r10_exit();
}

const SANE_Option_Descriptor *sane_r10_get_option_descriptor(SANE_Handle handle, SANE_Int index)
{
    if (handle != owner || index < 0 || (size_t)index >= sizeof(options) / sizeof(options[0]))
        return NULL;
    return &options[index];
}

SANE_Status sane_r10_control_option(SANE_Handle handle, SANE_Int index, SANE_Action action,
                                   void *value, SANE_Int *info)
{
    R10 *scan = handle;
    if (!sane_r10_get_option_descriptor(handle, index) || !value)
        return SANE_STATUS_INVAL;
    if (info)
        *info = 0;
    if ((index == 1 || index == 2) && action == SANE_ACTION_SET_VALUE) {
        if (scan->frame)
            return SANE_STATUS_DEVICE_BUSY;
        SANE_Word requested = *(SANE_Word *)value;
        SANE_Word dpi = requested < 225 ? LETTER_DPI_LOW : LETTER_DPI_HIGH;
        if (info)
            *info = (requested == dpi ? 0 : SANE_INFO_INEXACT) | SANE_INFO_RELOAD_PARAMS;
        *(SANE_Word *)value = dpi;
        set_resolution(scan, dpi);
    } else if (index == 3 && action == SANE_ACTION_SET_VALUE) {
        if (scan->frame)
            return SANE_STATUS_DEVICE_BUSY;
        scan->confirm_sheet = !!*(SANE_Word *)value;
    } else if (index == 4 && action == SANE_ACTION_SET_VALUE) {
        if (scan->frame)
            return SANE_STATUS_DEVICE_BUSY;
        if (strcmp(value, sources[0]) && strcmp(value, sources[1]))
            return SANE_STATUS_INVAL;
        bool duplex = !strcmp(value, sources[1]);
        if (duplex != scan->duplex)
            scan->next_sheet = false;
        scan->duplex = duplex;
    } else if (action == SANE_ACTION_GET_VALUE) {
        if (index == 4)
            strcpy(value, sources[scan->duplex]);
        else
            *(SANE_Word *)value = index == 0 ? (SANE_Word)(sizeof(options) / sizeof(options[0]))
                                  : index == 3 ? scan->confirm_sheet : scan->dpi;
    } else {
        return SANE_STATUS_INVAL;
    }
    return SANE_STATUS_GOOD;
}

SANE_Status sane_r10_get_parameters(SANE_Handle handle, SANE_Parameters *parameters)
{
    R10 *scan = handle;
    if (scan != owner || !scan)
        return SANE_STATUS_INVAL;
    *parameters = scan->parameters;
    return SANE_STATUS_GOOD;
}

static SANE_Status begin_buffered_page(R10 *scan)
{
    int width, height, depth;
    if (fscanf(scan->frame, "P6 %5d %5d %3d", &width, &height, &depth) != 3 ||
        fgetc(scan->frame) != '\n' || width != scan->parameters.pixels_per_line ||
        height != scan->parameters.lines || depth != 255)
        return SANE_STATUS_IO_ERROR;
    scan->remaining = (size_t)height * scan->parameters.bytes_per_line;
    return SANE_STATUS_GOOD;
}

static SANE_Status acquire(R10 *scan, const char *path)
{
    const char *worker = worker_path();
    char *args[8] = {(char *)worker, (char *)path, "--dpi",
                     scan->dpi == LETTER_DPI_LOW ? "150" : "300"};
    size_t argc = 4;
    if (scan->confirm_sheet)
        args[argc++] = "--confirm-sheet";
    if (scan->next_sheet)
        args[argc++] = "--next-sheet";
    if (scan->duplex)
        args[argc++] = "--duplex";
    args[argc] = NULL;
    posix_spawn_file_actions_t actions;
    pid_t child;
    int status;
    int error;

    scan->frame = tmpfile();
    if (!scan->frame)
        return SANE_STATUS_IO_ERROR;
    error = posix_spawn_file_actions_init(&actions);
    if (error)
        return SANE_STATUS_IO_ERROR;
    error = posix_spawn_file_actions_adddup2(&actions, fileno(scan->frame), STDOUT_FILENO);
    if (!error)
        error = posix_spawn(&child, worker, &actions, NULL, args, environ);
    posix_spawn_file_actions_destroy(&actions);
    if (error)
        return SANE_STATUS_IO_ERROR;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR)
            return SANE_STATUS_IO_ERROR;
    }
    if (!WIFEXITED(status))
        return SANE_STATUS_IO_ERROR;
    switch (WEXITSTATUS(status)) {
    case 0: break;
    case 2: return SANE_STATUS_NO_DOCS;
    case 3: return SANE_STATUS_DEVICE_BUSY;
    case 4: return SANE_STATUS_ACCESS_DENIED;
    default: return SANE_STATUS_IO_ERROR;
    }
    if (fseek(scan->frame, 0, SEEK_SET))
        return SANE_STATUS_IO_ERROR;
    SANE_Status result = begin_buffered_page(scan);
    scan->buffered_back = result == SANE_STATUS_GOOD && scan->duplex;
    return result;
}

SANE_Status sane_r10_start(SANE_Handle handle)
{
    R10 *scan = handle;
    SANE_Status status;
    if (scan != owner || !scan)
        return SANE_STATUS_INVAL;
    if (scan->cancelled) {
        close_frame(scan);
        scan->next_sheet = false;
    }
    if (scan->back_ready) {
        status = begin_buffered_page(scan);
        scan->back_ready = false;
        if (status != SANE_STATUS_GOOD) {
            close_frame(scan);
            scan->next_sheet = false;
        }
        return status;
    }
    if (scan->frame)
        return SANE_STATUS_DEVICE_BUSY;
    scan->cancelled = false;
    char *path = find_device();
    if (!path)
        return SANE_STATUS_INVAL;
    status = acquire(scan, path);
    free(path);
    if (scan->cancelled)
        status = SANE_STATUS_CANCELLED;
    if (status != SANE_STATUS_GOOD) {
        close_frame(scan);
        scan->next_sheet = false;
    }
    return status;
}

SANE_Status sane_r10_read(SANE_Handle handle, SANE_Byte *data, SANE_Int max, SANE_Int *length)
{
    R10 *scan = handle;
    if (scan != owner || !scan || max <= 0)
        return SANE_STATUS_INVAL;
    *length = 0;
    if (scan->cancelled) {
        close_frame(scan);
        return SANE_STATUS_CANCELLED;
    }
    if (!scan->frame)
        return SANE_STATUS_INVAL;
    if (!scan->remaining) {
        if (scan->back_ready)
            return SANE_STATUS_EOF;
        if (scan->buffered_back) {
            scan->buffered_back = false;
            scan->back_ready = true;
        } else {
            close_frame(scan);
            scan->next_sheet = true;
        }
        return SANE_STATUS_EOF;
    }
    size_t count = (size_t)max < scan->remaining ? (size_t)max : scan->remaining;
    if (fread(data, 1, count, scan->frame) != count) {
        close_frame(scan);
        scan->next_sheet = false;
        return SANE_STATUS_IO_ERROR;
    }
    scan->remaining -= count;
    *length = (SANE_Int)count;
    return SANE_STATUS_GOOD;
}

void sane_r10_cancel(SANE_Handle handle)
{
    R10 *scan = handle;
    if (scan == owner && scan)
        scan->cancelled = true;
}

SANE_Status sane_r10_set_io_mode(SANE_Handle handle, SANE_Bool nonblocking)
{
    if (handle != owner || !owner)
        return SANE_STATUS_INVAL;
    return nonblocking ? SANE_STATUS_UNSUPPORTED : SANE_STATUS_GOOD;
}

SANE_Status sane_r10_get_select_fd(SANE_Handle handle, SANE_Int *fd)
{
    (void)handle;
    (void)fd;
    return SANE_STATUS_UNSUPPORTED;
}

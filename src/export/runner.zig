//! Orquestación síncrona y de memoria acotada entre Source y Destination.

const std = @import("std");
const models = @import("models");
const interfaces = models.interfaces;
const types = models.types;
const batch_model = models.batch;

pub const Clock = struct {
    context: ?*anyopaque = null,
    now_ms_fn: ?*const fn (?*anyopaque) u64 = null,

    fn nowMs(self: Clock) u64 {
        const now = self.now_ms_fn orelse return 0;
        return now(self.context);
    }
};

pub const Event = struct {
    state: types.ExportState,
    rows_processed: u64 = 0,
    current_batch: u64 = 0,
    elapsed_ms: u64 = 0,
    rows_per_second: f64 = 0,
    error_info: ?types.ErrorInfo = null,
};

pub const Observer = struct {
    context: *anyopaque,
    publish_fn: *const fn (*anyopaque, Event) void,

    fn publish(self: Observer, event: Event) void {
        self.publish_fn(self.context, event);
    }
};

pub fn run(
    source: interfaces.Source,
    destination: interfaces.Destination,
    table: types.TableRef,
    cancellation: interfaces.Cancellation,
    clock: Clock,
    observer: Observer,
) interfaces.ModelError!Event {
    defer source.close();
    errdefer destination.abort();

    var event = Event{ .state = .connecting };
    const started_ms = clock.nowMs();
    observer.publish(event);

    const result = runInner(source, destination, table, cancellation, clock, started_ms, observer, &event) catch |err| {
        event.state = if (err == error.Cancelled) .cancelled else .failed;
        event.error_info = if (err == error.Cancelled) null else errorInfo(err);
        updateTiming(&event, clock, started_ms);
        observer.publish(event);
        return err;
    };
    return result;
}

fn runInner(
    source: interfaces.Source,
    destination: interfaces.Destination,
    table: types.TableRef,
    cancellation: interfaces.Cancellation,
    clock: Clock,
    started_ms: u64,
    observer: Observer,
    event: *Event,
) interfaces.ModelError!Event {
    if (cancellation.isCancelled()) return error.Cancelled;
    const columns = try source.open(table, cancellation);
    if (cancellation.isCancelled()) return error.Cancelled;
    try destination.begin(table, columns, cancellation);

    while (true) {
        if (cancellation.isCancelled()) return error.Cancelled;
        event.state = .reading;
        updateTiming(event, clock, started_ms);
        observer.publish(event.*);

        const maybe_batch = try source.next(cancellation);
        const value: batch_model.Batch = maybe_batch orelse break;
        if (cancellation.isCancelled()) return error.Cancelled;

        event.state = .writing;
        event.current_batch = value.sequence;
        observer.publish(event.*);
        try destination.writeBatch(value, cancellation);
        event.rows_processed = std.math.add(u64, event.rows_processed, @intCast(value.rows.len)) catch return error.Internal;
        updateTiming(event, clock, started_ms);
        observer.publish(event.*);
    }

    if (cancellation.isCancelled()) return error.Cancelled;
    try destination.finish(cancellation);
    event.state = .completed;
    event.error_info = null;
    updateTiming(event, clock, started_ms);
    observer.publish(event.*);
    return event.*;
}

fn updateTiming(event: *Event, clock: Clock, started_ms: u64) void {
    const now = clock.nowMs();
    event.elapsed_ms = if (now >= started_ms) now - started_ms else 0;
    event.rows_per_second = if (event.elapsed_ms == 0)
        0
    else
        @as(f64, @floatFromInt(event.rows_processed)) * 1000.0 / @as(f64, @floatFromInt(event.elapsed_ms));
}

fn errorInfo(err: interfaces.ModelError) types.ErrorInfo {
    const code: types.ErrorCode = switch (err) {
        error.Cancelled => .cancelled,
        error.InvalidArgument => .invalid_argument,
        error.Unavailable => .unavailable,
        error.SourceFailure => .source,
        error.DestinationFailure => .destination,
        error.OutOfMemory => .out_of_memory,
        error.Internal => .internal,
    };
    const message: []const u8 = switch (code) {
        .cancelled => "Exportación cancelada",
        .invalid_argument => "La configuración de exportación no es válida",
        .unavailable => "Una dependencia no está disponible",
        .source => "No se pudo leer la tabla Oracle",
        .destination => "No se pudo escribir el destino Parquet",
        .out_of_memory => "Memoria insuficiente para continuar",
        .internal => "Ocurrió un error interno durante la exportación",
    };
    return .{ .code = code, .message = message, .retryable = err == error.Unavailable };
}

/// Fuente y destino falsos para probar el orden de llamadas del runner.
const Fake = struct {
    batches_left: usize = 2,
    fail_write: bool = false,
    cancel_after_open: bool = false,
    opened: bool = false,
    closed: usize = 0,
    begun: bool = false,
    rows_written: usize = 0,
    finished: bool = false,
    aborted: usize = 0,
    sequence: u64 = 0,
    last_state: ?types.ExportState = null,

    const columns = [_]types.Column{.{ .name = "ID", .logical_type = .int64, .nullable = false }};
    const row = [_]types.Cell{types.Value{ .int64 = 1 }};
    const rows = [_]types.Row{ &row, &row, &row };

    fn from(pointer: *anyopaque) *Fake {
        return @ptrCast(@alignCast(pointer));
    }
    fn listSchemas(_: *anyopaque, _: interfaces.Cancellation) interfaces.ModelError![][]const u8 {
        return error.Internal;
    }
    fn listTables(_: *anyopaque, _: types.Identifier, _: interfaces.Cancellation) interfaces.ModelError![]types.TableRef {
        return error.Internal;
    }
    fn open(pointer: *anyopaque, _: types.TableRef, _: interfaces.Cancellation) interfaces.ModelError![]const types.Column {
        from(pointer).opened = true;
        return &columns;
    }
    fn next(pointer: *anyopaque, _: interfaces.Cancellation) interfaces.ModelError!?batch_model.Batch {
        const self = from(pointer);
        if (self.batches_left == 0) return null;
        self.batches_left -= 1;
        self.sequence += 1;
        return .{ .columns = &columns, .rows = &rows, .sequence = self.sequence };
    }
    fn close(pointer: *anyopaque) void {
        from(pointer).closed += 1;
    }
    fn begin(pointer: *anyopaque, _: types.TableRef, _: []const types.Column, _: interfaces.Cancellation) interfaces.ModelError!void {
        from(pointer).begun = true;
    }
    fn writeBatch(pointer: *anyopaque, value: batch_model.Batch, _: interfaces.Cancellation) interfaces.ModelError!void {
        const self = from(pointer);
        if (self.fail_write) return error.DestinationFailure;
        self.rows_written += value.rows.len;
    }
    fn finish(pointer: *anyopaque, _: interfaces.Cancellation) interfaces.ModelError!void {
        from(pointer).finished = true;
    }
    fn abort(pointer: *anyopaque) void {
        from(pointer).aborted += 1;
    }
    fn isCancelled(pointer: *anyopaque) bool {
        const self = from(pointer);
        return self.cancel_after_open and self.opened;
    }
    fn publish(pointer: *anyopaque, event: Event) void {
        from(pointer).last_state = event.state;
    }

    const source_vtable = interfaces.Source.VTable{ .list_schemas = listSchemas, .list_tables = listTables, .open = open, .next = next, .close = close };
    const destination_vtable = interfaces.Destination.VTable{ .begin = begin, .write_batch = writeBatch, .finish = finish, .abort = abort };

    fn runExport(self: *Fake) interfaces.ModelError!Event {
        return run(
            .{ .context = self, .vtable = &source_vtable },
            .{ .context = self, .vtable = &destination_vtable },
            .{ .schema = "S", .table = "T" },
            .{ .context = self, .is_cancelled_fn = isCancelled },
            .{},
            .{ .context = self, .publish_fn = publish },
        );
    }
};

test "run copia todos los lotes, finaliza y cierra la fuente" {
    var fake = Fake{};
    const event = try fake.runExport();
    try std.testing.expectEqual(types.ExportState.completed, event.state);
    try std.testing.expectEqual(@as(u64, 6), event.rows_processed);
    try std.testing.expectEqual(@as(u64, 2), event.current_batch);
    try std.testing.expectEqual(@as(usize, 6), fake.rows_written);
    try std.testing.expect(fake.finished);
    try std.testing.expectEqual(@as(usize, 0), fake.aborted);
    try std.testing.expectEqual(@as(usize, 1), fake.closed);
    try std.testing.expectEqual(types.ExportState.completed, fake.last_state.?);
}

test "run aborta el destino si falla una escritura" {
    var fake = Fake{ .fail_write = true };
    try std.testing.expectError(error.DestinationFailure, fake.runExport());
    try std.testing.expect(!fake.finished);
    try std.testing.expectEqual(@as(usize, 1), fake.aborted);
    try std.testing.expectEqual(@as(usize, 1), fake.closed);
    try std.testing.expectEqual(types.ExportState.failed, fake.last_state.?);
}

test "run cancelado no inicia el destino y lo aborta" {
    var fake = Fake{ .cancel_after_open = true };
    try std.testing.expectError(error.Cancelled, fake.runExport());
    try std.testing.expect(!fake.begun);
    try std.testing.expect(!fake.finished);
    try std.testing.expectEqual(@as(usize, 1), fake.aborted);
    try std.testing.expectEqual(@as(usize, 1), fake.closed);
    try std.testing.expectEqual(types.ExportState.cancelled, fake.last_state.?);
}

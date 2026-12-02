const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});

    const models = b.createModule(.{
        .root_source_file = b.path("src/models/root.zig"),
        .target = target,
        .optimize = optimize,
    });

    const oracle = b.createModule(.{
        .root_source_file = b.path("src/oracle/root.zig"),
        .target = target,
        .optimize = optimize,
    });
    oracle.addImport("models", models);

    const app = b.createModule(.{
        .root_source_file = b.path("src/main.zig"),
        .target = target,
        .optimize = optimize,
        .link_libc = true,
        .link_libcpp = false,
    });
    app.addImport("oracle", oracle);
    app.addImport("models", models);
    const export_module = b.createModule(.{
        .root_source_file = b.path("src/export/root.zig"),
        .target = target,
        .optimize = optimize,
    });
    export_module.addImport("models", models);
    app.addImport("export", export_module);
    const parquet = b.createModule(.{
        .root_source_file = b.path("src/parquet/destination.zig"),
        .target = target,
        .optimize = optimize,
    });
    parquet.addImport("models", models);
    app.addImport("parquet", parquet);
    const stdcpp_lib = b.graph.environ_map.get("STDCXX_LIB") orelse "/usr/lib/x86_64-linux-gnu/libstdc++.so.6";
    const gcc_s_lib = b.graph.environ_map.get("GCC_S_LIB") orelse "/lib/x86_64-linux-gnu/libgcc_s.so.1";
    app.addObjectFile(.{ .cwd_relative = stdcpp_lib });
    app.addObjectFile(.{ .cwd_relative = gcc_s_lib });
    app.addIncludePath(b.path("src/parquet"));
    app.addIncludePath(b.path("src/oracle/vendor/odpi-c/include"));
    // Si falta la configuración de PyArrow, falla el paso de compilación con
    // un mensaje claro en vez de abortar cualquier `zig build` (p. ej. --help).
    const pyarrow_env = b.graph.environ_map.get("PYARROW_DIR");
    const arrow_lib_env = b.graph.environ_map.get("PYARROW_ARROW_LIB");
    const parquet_lib_env = b.graph.environ_map.get("PYARROW_PARQUET_LIB");
    const pyarrow_ready = pyarrow_env != null and arrow_lib_env != null and parquet_lib_env != null;
    const pyarrow_dir = pyarrow_env orelse "";
    const arrow_lib = arrow_lib_env orelse "";
    const parquet_lib = parquet_lib_env orelse "";
    if (pyarrow_ready) addArrow(b, app, pyarrow_dir, arrow_lib, parquet_lib);
    app.addCSourceFiles(.{
        .root = b.path("src/oracle/vendor/odpi-c/src"),
        .files = &.{
            "dpiConn.c",           "dpiContext.c",    "dpiData.c",       "dpiDebug.c",
            "dpiDeqOptions.c",     "dpiEnqOptions.c", "dpiEnv.c",        "dpiError.c",
            "dpiGen.c",            "dpiGlobal.c",     "dpiHandleList.c", "dpiHandlePool.c",
            "dpiJson.c",           "dpiLob.c",        "dpiMsgProps.c",   "dpiObject.c",
            "dpiObjectAttr.c",     "dpiObjectType.c", "dpiOci.c",        "dpiOracleType.c",
            "dpiPool.c",           "dpiQueue.c",      "dpiRowid.c",      "dpiSodaColl.c",
            "dpiSodaCollCursor.c", "dpiSodaDb.c",     "dpiSodaDoc.c",    "dpiSodaDocCursor.c",
            "dpiStmt.c",           "dpiStringList.c", "dpiSubscr.c",     "dpiUtils.c",
            "dpiVar.c",            "dpiVector.c",
        },
        .flags = &.{"-std=c99"},
    });
    app.linkSystemLibrary("dl", .{ .use_pkg_config = .no });

    const exe = b.addExecutable(.{
        .name = "oracle-parquet-export",
        .root_module = app,
    });
    if (pyarrow_ready) {
        const compile_arrow = b.addSystemCommand(&.{"bash"});
        compile_arrow.addFileArg(b.path("scripts/build-arrow-shim.sh"));
        compile_arrow.addArg(pyarrow_dir);
        const shim_object = compile_arrow.addOutputFileArg("arrow_shim.o");
        compile_arrow.addFileInput(b.path("src/parquet/arrow_shim.cpp"));
        compile_arrow.addFileInput(b.path("src/parquet/arrow_shim.h"));
        exe.root_module.addObjectFile(shim_object);
    } else {
        const missing = b.addFail("PyArrow C++ requerido: define PYARROW_DIR, PYARROW_ARROW_LIB y PYARROW_PARQUET_LIB (scripts/oracle-read-probe.sh los calcula).");
        exe.step.dependOn(&missing.step);
    }
    b.installArtifact(exe);

    const run = b.addRunArtifact(exe);
    const run_step = b.step("run", "Run the capped Oracle to Parquet export probe");
    run_step.dependOn(&run.step);

    // Pruebas unitarias de la lógica que no necesita Oracle ni Arrow.
    const test_step = b.step("test", "Run unit tests");
    const runner_tests = b.createModule(.{ .root_source_file = b.path("src/export/runner.zig"), .target = target, .optimize = optimize });
    runner_tests.addImport("models", models);
    const protocol_tests = b.createModule(.{ .root_source_file = b.path("src/export/protocol.zig"), .target = target, .optimize = optimize });
    protocol_tests.addImport("models", models);
    const test_modules = [_]*std.Build.Module{
        protocol_tests,
        b.createModule(.{ .root_source_file = b.path("src/oracle/sql.zig"), .target = target, .optimize = optimize }),
        b.createModule(.{ .root_source_file = b.path("src/oracle/config.zig"), .target = target, .optimize = optimize }),
        runner_tests,
    };
    for (test_modules) |module| {
        const unit_tests = b.addTest(.{ .root_module = module });
        test_step.dependOn(&b.addRunArtifact(unit_tests).step);
    }
    // El otro lado del acuerdo de salida: el servidor Python debe reconocer las
    // mismas líneas (src/export/protocol_fixture.txt). Solo usa la biblioteca estándar.
    const python_tests = b.addSystemCommand(&.{ "python3", "-B", "-m", "unittest", "discover", "-p", "test_*.py", "-s" });
    python_tests.addDirectoryArg(b.path("scripts"));
    test_step.dependOn(&python_tests.step);
}

fn addArrow(b: *std.Build, app: *std.Build.Module, pyarrow_dir: []const u8, arrow_lib: []const u8, parquet_lib: []const u8) void {
    app.addIncludePath(.{ .cwd_relative = b.fmt("{s}/include", .{pyarrow_dir}) });
    app.addLibraryPath(.{ .cwd_relative = pyarrow_dir });
    app.addRPath(.{ .cwd_relative = pyarrow_dir });
    app.addObjectFile(.{ .cwd_relative = parquet_lib });
    app.addObjectFile(.{ .cwd_relative = arrow_lib });
}

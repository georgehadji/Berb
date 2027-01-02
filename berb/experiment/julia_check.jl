# Checks a generated Julia project without running it.
# DEVICE_FILE is supplied by Berb and not checked.
# Usage: julia julia_check.jl PROJECT_DIR DEVICE_FILE allowlist|denylist ALLOWED_PACKAGE ...
# Prints one "file<TAB>category<TAB>line<TAB>message" record per problem.

const DIR, DEVICE_FILE, POLICY, ALLOWED = ARGS[1], ARGS[2], ARGS[3], ARGS[4:end]

# Starting a process needs a Cmd, so `run` itself stays free as a variable name.
const FORBIDDEN = Set(Symbol.(["Cmd", "@cmd", "eval", "@eval", "include_string", "evalfile",
    "ccall", "@ccall", "cglobal", "llvmcall", "download", "Downloads", "symlink", "hardlink",
    "chmod", "chown", "unsafe_load", "unsafe_store!", "unsafe_wrap", "unsafe_pointer_to_objref",
    "Libc", "Libdl", "ENV", "getglobal", "Core"]))
const FORBIDDEN_CALLS = Set([:rm, :mv, :cp])

const files = sort([f for f in readdir(DIR) if endswith(f, ".jl") && f != DEVICE_FILE])
const local_modules = Set{String}()

report(file, category, line, message) =
    println(join((file, category, line, replace(string(message), r"\s+" => " ")), '\t'))

function collect_modules(ex)
    ex isa Expr || return
    ex.head === :module && push!(local_modules, string(ex.args[2]))
    foreach(collect_modules, ex.args)
end

function check_name(name::Symbol, file, line)
    name in FORBIDDEN && report(file, "security", line, "`$name` is not allowed")
end

function check_import(path, file, line)
    path isa Expr || return
    if path.head in (:(:), :as)
        check_import(path.args[1], file, line)
        return
    end
    package = string(path.args[1])
    (package in (".", "Base") || package in local_modules) && return
    if POLICY == "allowlist" && !(package in ALLOWED)
        report(file, "import", line, "package `$package` is not allowed; use only " *
            join(ALLOWED, ", "))
    elseif Base.find_package(package) === nothing
        report(file, "import", line, "package `$package` is not installed")
    end
end

function check_include(args, file, line)
    if length(args) != 1 || !(args[1] isa String) || !(args[1] in files || args[1] == DEVICE_FILE)
        report(file, "security", line, "`include` may only name a .jl file of the project")
    end
end

called(f) = f isa Expr && f.head === :. && length(f.args) == 2 && f.args[2] isa QuoteNode ?
    f.args[2].value : f

function walk(ex, file, line)
    if ex isa Symbol
        check_name(ex, file, line)
        ex in (:Base, :Main) && report(file, "security", line, "`$ex` may not be used as a value")
    elseif ex isa QuoteNode
        ex.value isa Symbol ? check_name(ex.value, file, line) : walk(ex.value, file, line)
    elseif ex isa Float32 && ex >= 10 && ex % 10 == 0
        # `4f1` is the Float32 number 40, not 4 times f1: no error, only wrong results.
        report(file, "number", line, "`f` or `F` after digits makes a Float32 number, here $ex, " *
            "not a product: write `4 * f1`, or Float32($ex) if the number is meant")
    elseif ex isa GlobalRef
        check_name(ex.name, file, line)
    elseif ex isa Expr
        if ex.head in (:error, :incomplete)
            cause = isempty(ex.args) ? "invalid syntax" : ex.args[1]
            report(file, "syntax", line, cause isa Exception ? sprint(showerror, cause) : cause)
            return line
        end
        if ex.head in (:using, :import)
            foreach(path -> check_import(path, file, line), ex.args)
        elseif ex.head === :call
            name = called(ex.args[1])
            name === :include && check_include(ex.args[2:end], file, line)
            name in FORBIDDEN_CALLS && report(file, "security", line, "`$name` is not allowed")
        elseif ex.head === :. && length(ex.args) > 1 && ex.args[1] in (:Base, :Main)
            foreach(arg -> walk(arg, file, line), ex.args[2:end])
            return line
        end
        quiet = ex.head in (:using, :import, :export, :public) || ex.head === :.
        for arg in ex.args
            if arg isa LineNumberNode
                line = arg.line
            elseif quiet && arg in (:Base, :Main)
                continue
            else
                walk(arg, file, line)
            end
        end
    end
    return line
end

const trees = [(f, Meta.parseall(read(joinpath(DIR, f), String); filename = f)) for f in files]
foreach(t -> collect_modules(t[2]), trees)
foreach(t -> walk(t[2], t[1], 1), trees)

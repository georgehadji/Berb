"""
Runs the same function for many independent items: on the GPU if there is one, otherwise on
all CPU threads. Berb supplies this file, and the experiment calls it without asking which.

It needs the package CUDA and an NVIDIA GPU; double precision is used on both. A function given
to it works on one item, takes and returns plain data (numbers, tuples, immutable structs) and
changes nothing else.
"""
module Device

export device_array, device_iterate, device_map, device_map!, device_name, next_random,
    wrap_angle

if Base.find_package("CUDA") !== nothing
    try
        import CUDA
    catch err
        println("note: CUDA did not load: ", first(sprint(showerror, err), 200))
    end
end
const HAS_CUDA = isdefined(@__MODULE__, :CUDA)
const ON_GPU = HAS_CUDA && CUDA.functional()

# A graphics driver may stop a GPU call that lasts seconds (Windows: 2 s), so
# `device_iterate` splits its work into calls of about this length.
const SECONDS_PER_CALL = 0.25

"""The type of `f` on elements of `inputs`; an error if a GPU could not hold or compute it."""
function plain_result_type(f, inputs...)
    result = Base.promote_op(f, map(eltype, inputs)...)
    isconcretetype(result) && isbitstype(result) || throw(ArgumentError(
        "the function must return plain data of one type for $(map(eltype, inputs)), but Julia " *
        "infers $result. Does it read a global that is not const?"))
    return result
end

function check_sizes(arrays...)
    allequal(map(size, arrays)) ||
        throw(DimensionMismatch("sizes differ: $(map(size, arrays))"))
    return nothing
end

@static if ON_GPU
    """The name of the processor that `device_map` and `device_iterate` use."""
    device_name() = "GPU $(CUDA.name(CUDA.device()))"

    """Copy `values` to the memory of the device. `Array(x)` copies them back."""
    device_array(values::AbstractArray) = CUDA.CuArray(values)

    on_device(values::CUDA.CuArray) = values
    on_device(values::AbstractArray) = CUDA.CuArray(values)

    """Set `results[i] = f(inputs[1][i], inputs[2][i], ...)` for every `i`, and wait for it."""
    function device_map!(f, results::CUDA.CuArray, inputs::AbstractArray...)
        check_sizes(results, inputs...)
        plain_result_type(f, inputs...)
        map!(f, results, map(on_device, inputs)...)
        CUDA.synchronize()
        return results
    end
else
    """The name of the processor that `device_map` and `device_iterate` use."""
    device_name() = "CPU with $(Threads.nthreads()) threads"

    """Copy `values` to the memory of the device. `Array(x)` copies them back."""
    device_array(values::AbstractArray) = Array(values)

    """Set `results[i] = f(inputs[1][i], inputs[2][i], ...)` for every `i`, and wait for it."""
    function device_map!(f, results::Array, inputs::AbstractArray...)
        check_sizes(results, inputs...)
        plain_result_type(f, inputs...)
        Threads.@threads for i in eachindex(results, inputs...)
            results[i] = f(map(input -> input[i], inputs)...)
        end
        return results
    end
end

"""A new device array with `f(inputs[1][i], inputs[2][i], ...)` for every `i`."""
function device_map(f, inputs::AbstractArray...)
    isempty(inputs) && throw(ArgumentError("device_map needs at least one array"))
    results = similar(device_array(first(inputs)), plain_result_type(f, inputs...))
    return device_map!(f, results, inputs...)
end

"""
Replace every state by `f(state)`, `steps` times, and return the states as a device array.

`f` is one step of a map or an integrator and returns the type it takes. An orbit that is
finished returns its state unchanged. `states` itself is not changed.
"""
function device_iterate(f, states::AbstractArray, steps::Integer)
    steps >= 0 || throw(ArgumentError("steps must not be negative"))
    plain_result_type(f, states) === eltype(states) || throw(ArgumentError(
        "one step must return a $(eltype(states)), the type it takes"))
    current = device_array(states)
    remaining, steps_per_call = Int(steps), 1
    while remaining > 0
        now = min(steps_per_call, remaining)
        seconds = @elapsed apply_steps!(f, current, now)
        remaining -= now
        if seconds < SECONDS_PER_CALL / 2
            steps_per_call *= 2
        elseif seconds > SECONDS_PER_CALL
            steps_per_call = max(1, steps_per_call ÷ 2)
        end
    end
    return current
end

apply_steps!(f, states, steps::Int) =
    device_map!(state -> repeated(f, state, steps), states, states)

function repeated(f, state, steps::Int)
    for _ in 1:steps
        state = f(state)
    end
    return state
end

"""
A uniform number in [0, 1) and the next generator state (SplitMix64), for noise inside a step.

Keep the `UInt64` in the state of the orbit and draw the first one with `rand(rng, UInt64)`.
"""
function next_random(generator::UInt64)
    generator += 0x9e3779b97f4a7c15
    bits = generator
    bits = (bits ⊻ (bits >> 30)) * 0xbf58476d1ce4e5b9
    bits = (bits ⊻ (bits >> 27)) * 0x94d049bb133111eb
    bits ⊻= bits >> 31
    return (bits >> 11) * 2.0^-53, generator
end

"""
`x` brought into 0 to 2π. Use it inside a step instead of `mod2pi`, which is slow on a GPU.

It is exact to rounding for an `x` of a few turns, as in a map that wraps at every step.
"""
wrap_angle(x::AbstractFloat) = x - 2 * oftype(x, pi) * floor(x / (2 * oftype(x, pi)))

println("device: ", device_name())

end

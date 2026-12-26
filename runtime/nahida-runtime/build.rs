fn main() {
    // Windows MSVC defaults the main thread stack to 1 MiB (half of python.exe's
    // 2 MiB and 1/8 of Linux's 8 MiB), which is too small for embedded CPython +
    // asyncio + Pydantic v2 call stacks.
    if std::env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc") {
        println!("cargo:rustc-link-arg=/STACK:8388608");
    }
}

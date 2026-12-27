// S0 only. Build as a shader_language_server binary in the pinned checkout.
use shader_sense::{
    shader::{HlslVersion, ShaderParams, ShaderStage},
    shader_error::ShaderDiagnosticSeverity,
    validator::{dxc::Dxc, validator::ValidatorImpl},
};
use std::{env, fs, path::PathBuf, time::Instant};

fn main() {
    let mut args = env::args_os().skip(1).map(PathBuf::from);
    let projects = args.next().expect("Unity projects directory");
    let mirror = args.next().expect("package mirror from shader_s0.py");
    let dxc = Dxc::new(Some(args.next().expect("Unity Frameworks directory"))).unwrap();
    println!("project,broken,flags,cycle,us,errors,expected_member_error");
    for (project, file, entry, target, states) in [
        (
            "MMD4Unity",
            "Assets/MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl",
            "MmdDepthVertex",
            "30",
            &[0, 1, 0][..],
        ),
        (
            "LaevatainRenderPipeline",
            "Assets/Scripts/Rendering/Shader/Common/DepthOnlyPass.hlsl",
            "DepthOnlyVertex",
            "20",
            &[0, 1, 3, 2, 0][..],
        ),
    ] {
        let root = projects.join(project);
        let path = root.join(file);
        let mut text = fs::read_to_string(&path).unwrap();
        if target == "20" {
            text.insert_str(
                0,
                "#include \"Assets/Scripts/Rendering/Shader/Lit/LitInput.hlsl\"\n",
            );
        }
        let mut params = ShaderParams::default();
        params.compilation.entry_point = Some(entry.into());
        params.compilation.shader_stage = Some(ShaderStage::Vertex);
        params.compilation.hlsl.version = HlslVersion::V2018;
        params.context.includes = vec![mirror.join(project), root];
        for broken in [false, true] {
            if broken {
                let start = text.find(&format!("{entry}(")).unwrap();
                let offset = start + text[start..].find("output.uv = TRANSFORM_TEX(").unwrap();
                text.insert_str(offset, "output.s0Missing = output.uv; ");
            }
            for cycle in 0..5 {
                for &flags in states {
                    let defs = &mut params.context.defines;
                    defs.clear();
                    for (name, value) in [
                        ("SHADER_API_D3D11", "1"),
                        ("SHADER_API_DESKTOP", "1"),
                        ("SHADER_STAGE_VERTEX", "1"),
                        ("SHADER_TARGET", target),
                    ] {
                        defs.insert(name.into(), value.into());
                    }
                    for (bit, name) in [(1, "_ALPHATEST_ON"), (2, "_PARALLAXMAP")] {
                        if flags & bit != 0 {
                            defs.insert(name.into(), "1".into());
                        }
                    }
                    let t = Instant::now();
                    let (_, result) = dxc
                        .validate_shader(&text, &path, &params, &mut |p| fs::read_to_string(p).ok())
                        .unwrap();
                    let us = t.elapsed().as_micros();
                    let errors: Vec<_> = result
                        .diagnostics
                        .iter()
                        .filter(|d| d.severity == ShaderDiagnosticSeverity::Error)
                        .collect();
                    let found = errors.iter().any(|d| d.error.contains("s0Missing"));
                    println!(
                        "{project},{broken},{flags},{cycle},{us},{},{found}",
                        errors.len()
                    );
                    assert_eq!(found, broken && flags & 1 != 0, "{errors:?}");
                    assert_eq!(errors.len(), usize::from(found), "{errors:?}");
                }
            }
        }
    }
}

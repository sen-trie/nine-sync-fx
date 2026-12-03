float4x4 WVP : WORLDVIEWPROJECTION;
float4 Diffuse : DIFFUSE <string Object = "Geometry";>;
texture Base : MATERIALTEXTURE;
sampler BaseSampler = sampler_state {
    Texture = <Base>; MinFilter = LINEAR; MagFilter = LINEAR; MipFilter = NONE;
    AddressU = WRAP; AddressV = WRAP;
};
struct Surface {
    float4 Position : POSITION;
    float2 UV : TEXCOORD0;
};
Surface VS(float4 position : POSITION, float2 uv : TEXCOORD0) {
    Surface output;
    output.Position = mul(position, WVP);
    output.UV = uv;
    return output;
}
float4 PS(Surface input, uniform bool textured) : COLOR {
    if (textured) return Diffuse * tex2D(BaseSampler, input.UV);
    return Diffuse;
}
technique Textured <string MMDPass = "object"; bool UseTexture = true;> {
    pass Draw { CullMode = NONE; VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(true); }
}
technique Untextured <string MMDPass = "object"; bool UseTexture = false;> {
    pass Draw { CullMode = NONE; VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(false); }
}

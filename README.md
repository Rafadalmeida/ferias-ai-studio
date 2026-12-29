# Férias AI Studio

Irmão do Mergulho AI Studio, feito para **vídeos de férias misturados**: hotel, praia, natureza, snorkeling e mergulho.
Passos: **Projeto → Montagem → Resolve → Som → Publicar**.

## Abrir
Duplo clique em **`Abrir Ferias AI Studio.bat`**. Da primeira vez instala as bibliotecas que faltarem.
Abre-se uma janela de aplicação (Edge em modo app), na porta 8766, por isso podes ter o Mergulho AI Studio aberto ao mesmo tempo.
Se algo correr mal, vê `registo_studio.txt`.

## O que faz de diferente
- **Classifica cada plano** como *terra*, *superfície* (praia, barco, piscina) ou *debaixo de água*, pelo que a imagem mostra
  (calibrado com Menorca: acerta ~97% em debaixo de água vs resto). A razão fica no relatório.
- **Cor:** debaixo de água usa o motor do Mergulho AI; em terra e à superfície uma correção neutra
  (equilíbrio de brancos, exposição, contraste e vibrance leves). Nada de tons magenta nos planos de terra.
- **Verticais** ficam de fora da montagem (aparecem marcados no passo 1).
- **Filme completo** por ordem cronológica, com **capítulos por dia**. Escolhes a duração no passo 2 (30 min por omissão;
  0 = sem limite). Primeiro sai o que está mau (tremido, vazio, repetido), depois o menos interessante, com pelo menos
  1 minuto por dia e planos de cada tipo.
- Em terra e à superfície há **mais tolerância a abanões** (1,5×): pessoas a andar e a falar não são cortadas por a câmara mexer.
- **Resumo** na batida da música, com planos de todos os dias e de cada tipo.
- **Som:** em terra ficam as vozes e o ambiente, com a música baixa por baixo, que baixa ainda mais quando o som natural sobe (vozes, risos — e também rajadas de vento);
  debaixo de água a música sobe e a respiração é suavizada. No passo 4 diz se exportaste a timeline **com** ou **sem**
  dissolves. Se o áudio não tiver a duração da montagem (porque mexeste na timeline), o Studio avisa e trata o som sem
  baixar a música nos momentos de som forte.

## Pastas
- `Projetos\<nome>\montagem` — `_filme.fcpxml` (+ sem dissolves), `_resumo.fcpxml`, comando de cor, `_classes.json`,
  relatório, miniaturas.
- `Projetos\<nome>\som` — põe aqui o áudio exportado do Resolve; o `_relax.wav` sai aqui.
- Música: por omissão a mesma pasta do Mergulho AI (`2 - Som\musica`); muda-se no passo 4.
- LUTs: `C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\LUT\FeriasAI\`.

O Férias AI Studio tem o seu próprio motor (`app\motor`) — o Mergulho AI Studio não é alterado.

---

## Requisitos e Instalação Manual

- **Python 3.10+** e **DaVinci Resolve 21 (Free ou Studio)**
- Instalar dependências:
  ```bash
  pip install -r requirements.txt
  ```
- Iniciar pelo terminal (alternativa ao `.bat`):
  ```bash
  python app/studio.py
  ```

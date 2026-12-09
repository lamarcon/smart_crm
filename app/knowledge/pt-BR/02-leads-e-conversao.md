# Leads e conversão

## O que é um Lead
Um contato comercial ainda não qualificado: nome, empresa, e-mail, telefone, segmento, origem (Site, Indicação, Instagram etc.), responsável e assistentes.

## Etapas do Lead
- **Em contato:** o Lead está sendo trabalhado. É a etapa inicial.
- **Lead descartado:** não vai virar negócio.
- **Lead convertido:** virou Negócio. Essa etapa só é alcançada pelo botão **Converter** (ou pela ferramenta do Assistente), nunca editando a etapa à mão.

## De onde vêm os Leads
- Cadastro manual na tela Leads.
- Importação de planilha (Administradores).
- Captação automática: sistemas externos (o bot do Instagram, um formulário do site) criam Leads com uma chave de captação gerada pelo Administrador.
- API v1, com um token pessoal.

## Converter um Lead em Negócio
Só Leads **Em contato** podem ser convertidos, e o Lead precisa ter nome e empresa preenchidos. Ao converter:
1. Se já existe uma Empresa com o mesmo nome (sem diferenciar acentos e maiúsculas), ela é reaproveitada; senão é cadastrada.
2. Se já existe um Contato com o mesmo e-mail, ou com o mesmo nome naquela empresa, ele é reaproveitado; senão é cadastrado.
3. É criado o Negócio "Oportunidade <empresa>", com o mesmo responsável, equipe e assistentes do Lead, na etapa inicial do funil escolhido (quando há vários funis, a tela pergunta qual).
4. O Lead passa para **Lead convertido** e o responsável recebe uma notificação.

Para converter, o usuário precisa poder alterar o Lead e criar Negócios (e criar Empresa e Contato, se forem novos).
